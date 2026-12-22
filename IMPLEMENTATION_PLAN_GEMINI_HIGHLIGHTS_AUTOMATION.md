# 新賽事自動入列 Google Sheet、Gemini Gmail Monitor 派工與多段精華無損合併整合實行計畫 (IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md)

> **更新日期**：2026-12-22  
> **版本狀態**：規劃草案 v2.2（雙分頁優先派發 `new_games_queue` × `baseball_pa_batch_queue` ＋ 三通道無損合併：GitHub Actions 全自動排程 / Colab CPU 一鍵批次 / 本機 CLI，待審核定稿）  
> **適用環境**：GitHub Actions ＋ Google Sheets API v4 / Google Drive API v3 / YouTube Data API v3 ＋ Google Apps Script (`Code.gs`) ＋ Gemini App Gmail Monitor（`baseball-pa-batch-dispatcher` ＋ `baseball-pa-highlight-clipper-gemini-vm`）＋ Google Colab（免費 CPU Runtime，雲端一鍵批次合併）＋ `ffmpeg` / `ffprobe`（雲端與本機雙用）  
> **核心目標**：徹底取代 v1.0 的本機 Chrome CDP 方案，改為直接接軌既有 `baseball-pa-highlight-clipper-gemini-vm` 專案之純雲端派工架構（**100% 僅消耗 Google AI Pro 訂閱額度、零付費 Gemini API、零瀏覽器模擬登入**）：
> 1. **新比賽官方文字紀錄偵測與優先插隊入列 Google Sheet**：`就是棒MWG` 每日偵測新完賽且實質抓到逐打席文字紀錄（`match_events > 0`）的場次，經跨雙分頁去重後直接寫入線上 Google Sheet 新增的優先分頁 **`new_games_queue`（`N001` 起編）**；由升級版 `Code.gs` 跨雙分頁嚴格單工並優先派發，預設透過單一常駐 `[BASEBALL_PA_NEW]` Gmail Monitor 即時觸發 `baseball-pa-batch-dispatcher` 與 `baseball-pa-highlight-clipper-gemini-vm` 剪輯精華並存至 `我的雲端硬碟\pirates_baseball\highlights`，**不需排在舊比賽之後也不受舊波次上限卡死**。
> 2. **多段精華影片無損合併與防誤傳加固（三通道互補）**：在 skill 產出分段並回寫 Sheet `DONE` / `NEEDS_REVIEW` 後，由**通道 A**（GitHub Actions `sync-highlights.yml`，含 `merge_only` 全自動定時／事件排程）、**通道 B**（Google Colab 免費 CPU Notebook 掛載 Drive 並以 `--stage-local-dir` 雲端一鍵大量批次合併）與**通道 C**（本機 CLI 備援）共同複用 `src/highlights_merge.py`，無損合併為完整 `{folder_name}.mp4`、通過 `ffprobe` 驗收、永久保留原始分段並將散落碎段自動收攏至 `mp4_segments/`，再交由 `src/highlights_sync.py` 上傳 YouTube 並同步 Track M 與戰情看板。

---

## 一、現況盤點與已確認設計決策

### 1.1 跨專案現況與實測盤點

#### A. `baseball-pa-highlight-clipper-gemini-vm` 既有純雲端派工引擎（已上線運作中）

實地查核 `C:\Users\chinl\OneDrive\文件\baseball-pa-highlight-clipper-gemini-vm` 原始碼與線上即時 Google Sheet `baseball_pa_batch_queue` 結果如下：

- **線上 Google Sheet**：`baseball_pa_batch_queue`（Spreadsheet ID：`1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M`），目前含 `CONFIG` 與 `baseball_pa_batch_queue` 兩個分頁；**v2.2 規劃新增優先分頁 `new_games_queue` 升級為「三頁雙佇列架構」**。
- **既有關鍵 Google Drive 資料夾 ID**：
  - 父層 `pirates_baseball`：`1TOsq9Azd8GyQHJBeuMXqRGlYfZ_SEYtB`
  - 精華目錄 `pirates_baseball/highlights`：`1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5`
- **實測 `CONFIG` 分頁現況（既有 14 項參數）**：

| 參數鍵名 | 實測目前值 | 說明 |
| :--- | :--- | :--- |
| `STATUS` | `ACTIVE` | 控制開關：`ACTIVE` / `PAUSED` / `AUTO_PAUSED` / `COMPLETED` |
| `COOLDOWN_HOURS` | `1` | 兩次派工最小間隔小時數（預設樣板為 `5.2`，目前試算表已依實測調整） |
| `DAILY_CAP` | `24` | 台灣時區每日最大派工數（預設樣板為 `3`，目前試算表已依實測調整） |
| `STALE_MINUTES` | `90` | 單筆任務超時判定分鐘數（預設樣板為 `120`） |
| `MAX_CONSECUTIVE_FAILS` | `2` | 連續失敗或超時幾次觸發自動熔斷（切換 `AUTO_PAUSED`） |
| `MAIL_SUBJECT_TAG` | `[BASEBALL_PA_JOB]` | `BUCKET_SIZE=0` 時之常駐 Gmail Monitor 辨識主旨標籤 |
| `LAST_DISPATCH_AT` | `2026-12-22T17:42:20+08:00` | 最近一次派工時間（腳本自動寫入） |
| `TODAY_DATE` | `2026-12-22` | 今日日期 `yyyy-MM-dd` `Asia/Taipei`（腳本自動寫入） |
| `TODAY_COUNT` | `15` | 今日已派工筆數（腳本自動寫入） |
| `CONSECUTIVE_FAILS` | `0` | 連續失敗/超時計數（成功由 Skill 歸 0） |
| `TOTAL_DISPATCHED` | `77` | 累計已派工筆數（腳本自動寫入） |
| `BUCKET_SIZE` | `1` | 分桶換串粒度：`0`=單一常駐監控、`1`=每支獨立新對話串（`[BPA_GXXX]`） |
| `WAVE_END_JOB_ID` | `G077` | 目前舊比賽波次上限（達上限後 v2.2 雙分頁模式改將 `LEGACY_QUEUE_STATUS` 設為 `WAVE_PAUSED`，不阻斷新賽） |
| `MULTI_URL_DELIMITER` | `,` | 單場超過兩段原片時於 `youtube_url`（D 欄）以逗號依播放順序分隔 |

- **實測 `baseball_pa_batch_queue` 完整 16 欄 Schema（`A`–`P`）與現況**：  
  `job_id`, `game_date`, `game_name`, `youtube_url`, `yt_video_id`, `official_pbp_url`, `official_game_id`, `pure_visual`, `status`, `attempts`, `pa_count`, `needs_review_count`, `drive_folder_url`, `error_note`, `updated_at`, `youtube_url_2`  
  *(目前執行至 **`G074`（`RUNNING`）**，尚餘 `G075`–`G170` 為 `PENDING`，其中 `G164`–`G170` 已實際使用 `P` 欄 `youtube_url_2` 支援單場雙段原片。)*
- **單分頁架構對「新比賽優先剪輯」的 3 個結構瓶頸**：
  1. **排隊塞車**：`Code.gs` 由上而下挑第一筆 `PENDING`，若新比賽接在 `G171+` 尾端，必須排在 90+ 場舊比賽之後才輪得到。
  2. **被舊波次上限卡死**：`G171` 超過現行 `WAVE_END_JOB_ID=G077`；且當舊賽跑完 `G077` 時，舊版 `pauseAtWaveBoundary_()` 會直接把全域 `CONFIG!STATUS` 改為 `PAUSED`，連帶阻斷新比賽派發。
  3. **監控模式衝突**：舊比賽採「每支獨立 `[BPA_GXXX]` 波次監控（Gemini App 上限 25 條）」，而新比賽每週僅數場，需要即時零人工插隊剪輯。
- **v2.2 目標：三頁雙佇列架構與 `CONFIG` 預計追加之 6 個控制參數**：  
  新增優先分頁 **`new_games_queue`**（18 欄標題 `A1:R1`，與舊分頁 `A`–`P` 完全相容並預留 `Q`/`R` 選填回寫欄；`job_id` 採獨立前綴 **`N001`、`N002`…**），並於 `CONFIG` 分頁尾端追加以下 6 項參數：

| 參數鍵名 | 預設初始值 | 型別 | 說明 |
| :--- | :--- | :---: | :--- |
| `PRIORITY_QUEUE_SHEET` | `new_games_queue` | string | 新比賽優先佇列分頁名稱（留空則退回原單分頁模式，100% 向下相容） |
| `PRIORITY_MAIL_SUBJECT_TAG` | `[BASEBALL_PA_NEW]` | string | 優先分頁於 `PRIORITY_BUCKET_SIZE=0` 時專用之常駐 Gmail Monitor 主旨標籤 |
| `PRIORITY_BUCKET_SIZE` | `0` | int | 優先分頁分桶粒度：`0`=單一常駐 `[BASEBALL_PA_NEW]`（免每週手動建監控）；`1`=每支獨立 `[BPA_NXXX]`（可隨時熱切換） |
| `PRIORITY_WAVE_END_JOB_ID` | `""` | string | 優先分頁波次上限（僅 `PRIORITY_BUCKET_SIZE>0` 時使用；空字串＝無上限，不受舊賽 `WAVE_END_JOB_ID` 阻擋） |
| `LEGACY_QUEUE_STATUS` | `ACTIVE` | string | 舊比賽分頁狀態：`ACTIVE`(正常) / `PAUSED`(手動僅停舊賽) / `WAVE_PAUSED`(已達 `WAVE_END_JOB_ID`，不阻斷新賽) / `COMPLETED`(舊賽全數完工) |
| `WAVE_NOTIFIED_LIMIT` | `""` | string | 系統自動寫入：記錄已寄出 `[WAVE_DONE]` 提醒的 `WAVE_END_JOB_ID`，避免每 30 分鐘重複寄信；更新 `WAVE_END_JOB_ID` 後自動解鎖 |

- **既有雲端派工鏈（零外部付費 API）**：
  1. `batch_orchestrator/apps_script/Code.gs`：每 30 分鐘觸發一次，內建 `LockService.getScriptLock()`、台灣時區跨日重置、嚴格單工（`MAX_CONCURRENT = 1`）、超時回收（`TIMEOUT_CHECK`）、連續失敗熔斷（`AUTO_PAUSED`）、波次上限保護（`WAVE_END_JOB_ID`）。**v2.2 Phase 0 將升級為跨雙分頁嚴格單工與優先派發引擎。**
  2. 挑第一筆 `PENDING`（v2.2 優先 `new_games_queue`，無可派新賽才挑 `baseball_pa_batch_queue`）改標 `QUEUED_MAIL` 後，寄送固定 `key: value` 結構化純文字郵件給自己（帶入 `sheet_name` 與 `queue_tier`；新賽預設 `[BASEBALL_PA_NEW]`，舊賽維持 `[BPA_GXXX]`）。
  3. **Gemini App Gmail Monitor** 偵測郵件後啟動全新獨立 Task，疊加兩個 Skill：
     - `baseball-pa-batch-dispatcher/SKILL.md`：嚴格單場隔離、Drive `1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5` 冪等防重工、鎖定 `RUNNING`、止損上限、清理 `/tmp` 與 `/dev/shm`、回寫郵件指定之 `sheet_name`（`DONE` / `NEEDS_REVIEW` / `FAILED`）與 `CONFIG!CONSECUTIVE_FAILS` 閉環。
     - `baseball-pa-highlight-clipper-gemini-vm/SKILL.md`：執行 Stage 0（先跑 `parse_myscore_pbp.py`）→ Stage 1（`waves of 4`）→ Stage 1.6（16 道硬卡控）→ Stage 2A → Stage 3（`<= 6.2 MB` 分段檔、平行 5–8 檔批次上傳 `mp4_segments/` ＋ `concat_list.txt` ＋ `segments_manifest.json` ＋ 4 伴隨檔）。

#### B. `就是棒MWG` 專案與 Google Drive `highlights/` 實測盤點

1. **Google Drive `highlights/` 現況（共 74 個場次資料夾，6 場未合併）**：

| 目錄型態 | 數量 | 場次資料夾名稱 | 分段檔案數 | 目錄特徵與實測狀態 |
| :--- | :---: | :--- | :---: | :--- |
| **型態 A** | 5 | `20260403_8087_mDbhMXLXHvA_【臺中U12_小聯盟】G8_台中小海盜(白)_vs_台中擊速王牌` | 32 | 分段位於 `mp4_segments/`；無 `concat_list.txt` |
| **型態 A** | — | `20260411_8161_4tHNXQOtV9c_【臺中U8】G9_台中小海盜(黑)_vs_台中小洋基` | 149 | 分段位於 `mp4_segments/`；無 `concat_list.txt` |
| **型態 A** | — | `20260502_8360__PqyNudo1P4_【臺中U12_大聯盟】G19_德芙蘭黑熊_vs_台中小海盜` | 72 | 分段位於 `mp4_segments/`；無 `concat_list.txt` |
| **型態 A** | — | `20260502_8362_Ik1ybtsrEiE_【臺中U12_小聯盟】G15_種子棒球學校_vs_台中小海盜(黑)` | 54 | 分段位於 `mp4_segments/`；含 `concat_list.txt` |
| **型態 A** | — | `20260502_8363_uQ0znXwIe2I_【臺中U12_小聯盟】G16_台中小海盜(黑)_vs_台中戰狼` | 42 | 分段位於 `mp4_segments/`；含 `concat_list.txt` |
| **型態 B** | 1 | `20260405_8096_BH_M_mE5vsA_【臺中U10_大聯盟】G15_東螺犀_vs_台中小海盜(白)A` | 105 | **105 支 `*_part01_PA01a.mp4`～`*_part105_PA46d.mp4` 直接散落於場次根目錄**；含 `concat_list.txt` 與 `segments_manifest.json`（`max_mb: 6.2`、`total_pas: 46`、`total_segments: 105`、`total_size_mb: 442.253`） |

> [!CAUTION]
> **P0 配額爆炸風險（型態 B 碎段誤傳）**：  
> 現有 `src/highlights_sync.py` 雖已排除 `mp4_segments/` 子資料夾，但**尚未過濾場次根目錄中的分段影片檔**。若直接對 `highlights/` 執行上傳，`20260405_8096_...` 的 105 支碎段會被誤判為 105 支獨立精華影片逐一上傳 YouTube，瞬間耗盡 `videos.insert` 獨立配額池（預設 100 次/日、1 unit/次）並觸發頻道滾動 24 小時上傳上限（`uploadLimitExceeded`）。此外，部分舊場次 `mp4_segments/` 內含有非純文字之 `concat_list.gdoc` 捷徑，且 Linux 產出的 `concat_list.txt` 內含 `/tmp/baseball_pa_G071/...` 路徑與編碼差異，合併時不可直接交給本機 `ffmpeg`。

2. **資料庫 `data/pirates.db` 與 OAuth 權限現況**：
   - 全庫目前統計：`scored_with_pbp = 190`、`scored_with_events = 190`、`unscored_with_events = 0`；未完賽場次（如 `2026-12-19` `match_id=8877, 8878`、`2026-12-20` `match_id=9164`）會預先掛上 `pbp_url` 且可能已有 `match_videos`，但 `away_score`/`home_score` 為 `NULL`、`match_events` 為 `0`。
   - `.github/workflows/update-data.yml` 執行 `clips_pipeline.py --manifest-mode only` 時僅對已有 Manifest 的場次呼叫 `match_events.py`，因此新場次入列偵測器須主動針對候選新場次執行禮貌驗證（單線程 `>= 1.6s`＋快取 `data/raw_html/matches/`）。
   - 專案 `.env` 與 `scripts/setup_google_oauth.py` 目前僅有 `https://www.googleapis.com/auth/drive` 與 `https://www.googleapis.com/auth/youtube` scope；整合寫入 Google Sheet 須新增 **`https://www.googleapis.com/auth/spreadsheets`** scope 並於 GCP 啟用 Google Sheets API。

### 1.2 已確認核心設計決策

> [!NOTE]
> **決策 1（交付節奏）**：本次僅更新本整合實行計畫 Markdown（v2.2），不更動線上 Google Sheet 與任何程式碼；待核准定稿進入實作後，依序執行 **Phase 0（線上試算表新增 `new_games_queue` 與補齊 `CONFIG` 6 項參數 ＋ 升級 `Code.gs` / `baseball-pa-batch-dispatcher/SKILL.md` / `CONFIG.csv` / `package_skills.py` / `RUNBOOK_DEPLOY_AND_PILOT.md` 並重打包 ZIP）** → Phase 1 → Phase 2 → Phase 3。

> [!IMPORTANT]
> **決策 2（功能 1 架構 — 雙分頁優先派發 × 100% 純雲端閉環）**：  
> 徹底移除 v1.0 的本機 Chrome CDP / Playwright 與重複佇列檔 `data/gemini_dispatch_queue.json`。將線上試算表升級為三頁雙佇列：**`new_games_queue`**（新比賽優先分頁，獨立前綴 `N001+`）與既有 **`baseball_pa_batch_queue`**（歷史補剪分頁，`G001`–`G170`）。`就是棒MWG` 新增 **`src/batch_queue_enqueue.py`** 於 `update-data.yml` 偵測新完賽且有實質官方文字紀錄（`match_events > 0`）的場次，經**跨雙分頁聯集去重**後透過 Google Sheets API v4 追加 `PENDING` 至 `new_games_queue`。新比賽監控預設採 **`PRIORITY_BUCKET_SIZE = 0` ＋ `[BASEBALL_PA_NEW]`**（1 條常駐監控，佔 1/25 名額；餘 24 條留給舊比賽 `[BPA_GXXX]` 波次；日後隨時可於 `CONFIG` 熱切為 `1`）；兩分頁共用同一配額池與嚴格單工鎖，且舊分頁達 `WAVE_END_JOB_ID` 時僅改標 `LEGACY_QUEUE_STATUS = WAVE_PAUSED`，絕不阻斷新賽自動插隊。

> [!NOTE]
> **決策 3（功能 2 觸發時機 — 三通道互補：GitHub Actions 全自動排程 ＋ Colab 免費 CPU 一鍵批次 ＋ 本機備援）**：  
> 當 `baseball-pa-batch-dispatcher` 完成剪輯並將 Sheet 回寫為 `DONE` / `NEEDS_REVIEW`、分段落地至 Drive `highlights/` 後，統一複用 `src/highlights_merge.py`，並依執行情境採三通道分工：
> - **通道 A（全自動無人值守排程主力）**：GitHub Actions `.github/workflows/sync-highlights.yml`（Drive API v3 ＋ `ffmpeg`，使用既有 `GOOGLE_REFRESH_TOKEN` 免瀏覽器互動 OAuth），支援 **`merge_only`** 純合併回存 Drive（不消耗 YouTube 每日配額）與標準合併上傳閉環，可由定期 Cron 排程或選配 `scripts/gas/trigger_sync_highlights.gs` 事件驅動。
> - **通道 B（雲端一鍵大量批次）**：`notebooks/colab_highlights_merge.ipynb`（使用**免費標準 CPU Runtime，消耗 0 GPU 運算單元**），掛載 Google Drive 並搭配 **`--stage-local-dir /content/merge_stage`** 避開 Drive FUSE 隨機讀寫瓶頸，適合歷史補剪期免開本機電腦批次清倉大量累積場次。*(平台限制說明：一般消費版 Google Colab 無原生 Cron 定時排程器，且 `drive.mount()` 需瀏覽器互動式 OAuth 授權；Pro+ 背景執行亦僅延續手動啟動之工作階段，故 Colab 定位為「雲端半自動一鍵執行」，不作為無人值守定時排程引擎。)*
> - **通道 C（本機高速備援）**：`src/highlights_merge.py --local-dir "G:\我的雲端硬碟\pirates_baseball\highlights" --scan-subfolders` 即時單場除錯或驗收。

> [!NOTE]
> **決策 4（來源分段保護策略 — 永久保留＋型態 B 自動收攏）**：  
> 所有原始分段合併驗收後**永久保留不刪除**；型態 B 散落於場次根目錄的碎段（單打席、拆分與多打席組合檔名）以及 `concat_list.txt`、`segments_manifest.json` 自動收攏移入 `mp4_segments/`，搭配 `src/highlights_sync.py` 碎段檔名過濾防呆，確保只有合併成品 `{folder_name}.mp4` 會上傳至 YouTube 並移入 `uploaded/`。

---

## 二、端到端整合系統架構與狀態流轉

### 2.1 跨專案全雲端閉環架構圖

```mermaid
flowchart TD
    subgraph MWG_IN["就是棒MWG：新賽事偵測層 (GitHub Actions)"]
        MS["myscore.games (賽程/比分/文字紀錄)"] --> UD["update-data.yml\n(每日 09:41 同步賽果與原片配對)"]
        UD --> ENQ["src/batch_queue_enqueue.py\n(驗證 match_events > 0 + 跨雙分頁去重)"]
    end

    subgraph CLIPPER["baseball-pa-highlight-clipper-gemini-vm：雙分頁優先派工層"]
        NEWQ["Google Sheet 分頁\nnew_games_queue (優先 N001+)"]
        OLDQ["Google Sheet 分頁\nbaseball_pa_batch_queue (舊賽 G001~G170)"]
        CFG["Google Sheet 分頁\nCONFIG (共用配額/熔斷 + 優先參數)"]
        GAS["Apps Script: Code.gs\n(每 30 分鐘 LockService 巡檢\n跨分頁嚴格單工 + 優先挑單)"]
        M_NEW["Gmail Monitor：新賽常駐 (1 條)\n[BASEBALL_PA_NEW] (預設 BUCKET=0)"]
        M_OLD["Gmail Monitor：舊賽波次 (24 條)\n[BPA_GXXX] (BUCKET=1)"]
        DISP["baseball-pa-batch-dispatcher Skill\n(依 sheet_name 回寫對應分頁\nCONSECUTIVE_FAILS 回寫 CONFIG)"]
        CLIP["baseball-pa-highlight-clipper-gemini-vm Skill\n(Stage 0-3 產出 <=6.2MB 分段 + Manifest)"]
        HIST["歷史 170 場補剪清單\n(G001~G170)"] --> OLDQ
        NEWQ -->|"1. 跨分頁單工聯檢\n2. 優先挑選第一筆 PENDING"| GAS
        OLDQ -->|"3. new_games_queue 無 PENDING\n且未超 WAVE_END_JOB_ID 才派發"| GAS
        CFG --> GAS
        GAS -->|"sheet_name: new_games_queue\nqueue_tier: PRIORITY"| M_NEW
        GAS -->|"sheet_name: baseball_pa_batch_queue\nqueue_tier: LEGACY"| M_OLD
        M_NEW --> DISP
        M_OLD --> DISP
        DISP --> CLIP
        CLIP -->|"回寫 DONE / NEEDS_REVIEW 至原分頁"| NEWQ
        CLIP -->|"回寫 DONE / NEEDS_REVIEW 至原分頁"| OLDQ
        CLIP -.->|"歸 0 或 +1"| CFG
    end

    ENQ -->|"Google Sheets API v4\nappend PENDING (N001+)"| NEWQ
    CLIP -->|"產出分段與伴隨檔"| GDRV["Google Drive\npirates_baseball/highlights/{folder}/"]

    subgraph MWG_OUT["就是棒MWG：三通道無損合併、上傳與看板發布層"]
        TRIG["通道 A 觸發：Cron 排程\n或 trigger_sync_highlights.gs (雙分頁聯掃)"]
        GHA["通道 A：GitHub Actions\nsync-highlights.yml\n(Drive API v3 + ffmpeg)"]
        COLAB["通道 B：Colab 免費 CPU Notebook\ncolab_highlights_merge.ipynb\n(drive.mount + --stage-local-dir)"]
        LOC["通道 C：本機 CLI 備援\nsrc/highlights_merge.py --local-dir"]
        MRG["src/highlights_merge.py\n(完整性閘門 + 三層排序 + ffmpeg -c copy\n+ ffprobe 驗收 + 型態 B 收攏)"]
        SYNC["src/highlights_sync.py\n(碎段防呆 + 上傳 YouTube unlisted\n+ 移入 uploaded/ + 去敏 Manifest)"]
        TM["highlights_match.py\n+ Track M clips_pipeline.py --manifest-mode only\n+ export_pbp_review.py + export_json.py"]
        PAGES["GitHub Pages 戰情看板部署"]
        TRIG --> GHA
        GHA --> MRG
        COLAB --> MRG
        LOC --> MRG
        GHA -->|"merge_only=true\n(純合併回存 Drive)"| GDRV
        COLAB -->|"flush_and_unmount\n回存成品與收攏碎段"| GDRV
        COLAB -.->|"選配 GITHUB_PAT\n觸發上傳"| GHA
        MRG -->|"原子輸出 {folder_name}.mp4"| SYNC
        SYNC --> TM
        TM --> PAGES
    end

    NEWQ -.->|"優先掃描 DONE / NEEDS_REVIEW"| TRIG
    OLDQ -.->|"次掃 DONE / NEEDS_REVIEW"| TRIG
    GDRV --> MRG
    TM -.->|"選配回寫命中分頁 Q/R 欄"| NEWQ
    TM -.->|"選配回寫命中分頁 Q/R 欄"| OLDQ
```

### 2.2 跨系統單場任務狀態生命週期

*(兩分頁 `new_games_queue` 與 `baseball_pa_batch_queue` 共用同一單場任務生命週期；差別在於新賽寫入 `new_games_queue` 並優先派發。)*

```mermaid
stateDiagram-v2
    [*] --> PENDING: "batch_queue_enqueue.py 寫入 new_games_queue (N001+)"
    PENDING --> QUEUED_MAIL: "Code.gs 寄出任務郵件 (附 sheet_name)"
    QUEUED_MAIL --> RUNNING: "batch-dispatcher 鎖定原分頁執行"
    QUEUED_MAIL --> TIMEOUT_CHECK: "超過 STALE_MINUTES"
    RUNNING --> TIMEOUT_CHECK: "超過 STALE_MINUTES"
    RUNNING --> DONE: "剪輯完成 (0 待確認)"
    RUNNING --> NEEDS_REVIEW: "剪輯完成 (含待確認盲區)"
    RUNNING --> FAILED: "下載失敗或 Stage 1.6 止損"
    TIMEOUT_CHECK --> PENDING: "管理員重設 (attempts < 3)"
    TIMEOUT_CHECK --> AUTO_PAUSED: "共用 CONSECUTIVE_FAILS >= 2 熔斷"
    FAILED --> AUTO_PAUSED: "共用 CONSECUTIVE_FAILS >= 2 熔斷"
    DONE --> MERGED_UPLOADED: "highlights_merge + highlights_sync 完成"
    NEEDS_REVIEW --> MERGED_UPLOADED: "highlights_merge + highlights_sync 完成"
    MERGED_UPLOADED --> DASHBOARD_SYNCED: "Track M 與 GitHub Pages 同步完成"
    DASHBOARD_SYNCED --> [*]
```

---

## 三、功能 1 詳細技術設計：雙分頁優先派發、新場次偵測與自動入列 `new_games_queue`

### 3.1 「新比賽有抓到官方文字紀錄」精準判定契約（6 項條件）

`detect_enqueue_candidates()` 必須同時滿足以下 6 項條件，才將場次附加為 `PENDING`：

1. **已完賽且具備文字紀錄網址**：`m.away_score IS NOT NULL AND m.home_score IS NOT NULL AND m.pbp_url IS NOT NULL`（避免誤觸未開賽預先掛上的 `pbp_url`）。
2. **已配對原比賽 YouTube 影片**：關聯 `match_videos` 筆數 `> 0`（單段或多段原片皆可，依 `sort_order` 排序）。
3. **實質逐打席文字事件已上線**：針對 `match_events == 0` 之候選新場次，主動呼叫 `src/match_events.py` 的 `fetch_and_parse_matches(match_ids=..., parse_only=...)`（單線程循序、間隔 `>= 1.6s`、讀寫 `data/raw_html/matches/` 本地快取），確認解析後 `match_events` 筆數 `> 0`。
4. **海盜內戰雙視角歸併防重複**：比照 `scripts/export_match_links.py`，統一以 `event_key = pbp_url or boxscore_url` 歸併同場白隊／黑隊兩筆 `matches.id` 為單一任務列。
5. **三層去重防呆（含跨雙分頁聯集去重）**：
   - 同時讀取 **`new_games_queue` 與 `baseball_pa_batch_queue` 兩個分頁的所有既有列**（不論狀態為 `PENDING` / `QUEUED_MAIL` / `RUNNING` / `DONE` / `NEEDS_REVIEW` / `FAILED` / `TIMEOUT_CHECK`），建立聯集 `existing_yt_ids`（多段原片會同時檢查 `youtube_url` 與 `youtube_url_2` 內所有 11 碼 ID）與 `existing_official_game_ids`，確保 `G001`–`G170` 已收錄過的任何場次絕不會被重複寫入 `new_games_queue`；
   - 本地 `data/gemini_manifests/` 尚無對應 `yt_video_id.json`；
   - 資料庫 `match_highlights` 尚無該場次精華關聯。
6. **歷史切齊保護（`--since`）**：預設僅自動偵測近期新賽事（如 `--since 2026-12-01`），因既有歷史場次已由 `G001`–`G170` 覆蓋；日後需補派舊場次可透過 `--backfill-match-ids` 明確指定（並可選 `--target-sheet baseball_pa_batch_queue` 寫回舊分頁）。

### 3.2 Google Sheet 雙分頁共用 18 欄精準對應規格（`A`–`P` ＋ 選填 `Q`–`R`）

`new_games_queue`（新建）與 `baseball_pa_batch_queue`（既有）共用完全一致的 18 欄標題列（`A1:R1`），`new_games_queue` 建議凍結第 1 列並套用粗體標題：

| 欄 | 欄位名稱 | 寫入來源與格式規範 | 範例 |
| :---: | :--- | :--- | :--- |
| `A` | `job_id` | 寫入 `new_games_queue` 時依該分頁既有最大 `N(\d+)` 自動遞增（如 `N001` → `N002`）；若透過 `--target-sheet baseball_pa_batch_queue` 補派舊賽則沿用 `G(\d+)`（如 `G170` → `G171`） | `N001` |
| `B` | `game_date` | `match_date_iso` 移除 `-` 轉 `YYYYMMDD` | `20261220` |
| `C` | `game_name` | 優先取原片標題，複用 `generate_queue_csv.py` 的 `sanitize_game_name()`（移除非法檔名字元、空白轉 `_`）；無標題則組裝 `{age_group}_{away}_vs_{home}` | `【臺中U12_小聯盟】G26_台中小海盜(黑)_vs_台中擊速王牌` |
| `D` | `youtube_url` | 第 1 段原片網址；若超過 2 段，依 `CONFIG!MULTI_URL_DELIMITER`（預設 `,`）依播放順序串接 | `https://www.youtube.com/watch?v=...` |
| `E` | `yt_video_id` | 第 1 段主 11 碼 `video_id` | `XXXXXXXXXXX` |
| `F` | `official_pbp_url` | `matches.pbp_url` | `https://myscore.games/show_text.php?id=10234&game_id=468` |
| `G` | `official_game_id` | 由 `official_pbp_url` 參數 `?id=` 解析（複用 `extract_site_match_id()`） | `10234` |
| `H` | `pure_visual` | 預設 `FALSE` | `FALSE` |
| `I` | `status` | 固定初始狀態 `PENDING` | `PENDING` |
| `J` | `attempts` | 固定初始值 `0` | `0` |
| `K`–`O` | `pa_count`, `needs_review_count`, `drive_folder_url`, `error_note`, `updated_at` | 保留空字串（由 `Code.gs` 與 `baseball-pa-batch-dispatcher` 執行時回填至原分頁） | `""` |
| `P` | `youtube_url_2` | 單場恰好 2 段原片時填入第 2 段網址；否則留空（相容既有 `G164`–`G170` 格式） | `https://www.youtube.com/watch?v=...` |
| `Q` *(選填)* | `yt_highlight_url` | 合併上傳完成後由 `highlights_sync.py --writeback-sheet` 選配回填至命中分頁 | `https://www.youtube.com/watch?v=...` |
| `R` *(選填)* | `merge_status` | `PENDING_MERGE` / `MERGED_UPLOADED` / `DASHBOARD_SYNCED`（供 GAS 避免重複觸發） | `MERGED_UPLOADED` |

> [!TIP]
> **向下相容保證**：`Code.gs` 的 `readQueue_()` 會動態讀取標題列建立 `colIndex` 並以欄名存取，因此兩分頁尾端預留 `Q` / `R` 兩欄完全不會影響既有派工與 `baseball-pa-batch-dispatcher` 運作。

### 3.3 雙分頁優先派發、`CONFIG` 協調契約與派工層配套升級（Phase 0）

#### A. `Code.gs` 雙分頁優先派發與安全控管升級規格
- **`DEFAULT_CONFIG` 擴充**：補齊第一節表列之 6 個新參數（`PRIORITY_QUEUE_SHEET`、`PRIORITY_MAIL_SUBJECT_TAG`、`PRIORITY_BUCKET_SIZE`、`PRIORITY_WAVE_END_JOB_ID`、`LEGACY_QUEUE_STATUS`、`WAVE_NOTIFIED_LIMIT`）及線上既有 `MULTI_URL_DELIMITER`。
- **雙分頁安全讀取 `readQueue_(ss, sheetName, isOptional)`**：回傳 `{ sheet, sheetName, colIndex, rows }`；若 `CONFIG!PRIORITY_QUEUE_SHEET` 為空或尚未建立該分頁，回傳 `null` 並自動降級為原單分頁行為。
- **跨分頁嚴格單工與超時聯檢 `inspectActiveAndRecoverStale_(ss, configState, queues, cfg)`**：同時掃描 `[priorityQueue, legacyQueue]` 內所有 `RUNNING` 與 `QUEUED_MAIL` 列。任一分頁仍有未超時任務即回傳 `hasActiveWorker: true`（嚴守 `MAX_CONCURRENT = 1`）；逾時超過 `STALE_MINUTES` 者就地回寫所屬分頁為 `TIMEOUT_CHECK` 並累加共用 `CONSECUTIVE_FAILS`。
- **嚴格優先挑單邏輯 `selectDispatchCandidate_(configState, priorityQueue, legacyQueue, cfg)`**：
  1. **第一順位（`new_games_queue`）**：找第一筆 `PENDING`；若設定了 `PRIORITY_WAVE_END_JOB_ID` 且超出上限，則記 log 並視需要寄送單次 `[PRIORITY_WAVE_DONE]` 提醒而不阻斷舊賽；否則立即優先派發。
  2. **第二順位（`baseball_pa_batch_queue`）**：
     - 若 `cfg.LEGACY_QUEUE_STATUS === 'PAUSED'`，略過舊賽並維持全域 `STATUS = ACTIVE`（待機接收新賽）。
     - 若無 `PENDING`：雙分頁模式下僅將 `LEGACY_QUEUE_STATUS` 設為 `COMPLETED`（僅在**兩分頁皆無 `PENDING`** 時才將全域 `STATUS` 設為 `COMPLETED`）。
     - 若有 `PENDING` 且超過 `WAVE_END_JOB_ID`：雙分頁模式下僅將 `LEGACY_QUEUE_STATUS` 設為 `WAVE_PAUSED`，且僅當 `WAVE_NOTIFIED_LIMIT !== cfg.WAVE_END_JOB_ID` 時寄出**單次** `[WAVE_DONE]` 提醒並寫入 `WAVE_NOTIFIED_LIMIT = cfg.WAVE_END_JOB_ID`，**維持全域 `STATUS = ACTIVE`**，不阻斷新比賽自動插隊；日後調大 `WAVE_END_JOB_ID` 即自動恢復 `LEGACY_QUEUE_STATUS = ACTIVE` 並清除過期的 `WAVE_NOTIFIED_LIMIT`。
- **動態主旨標籤與完整郵件欄位**：
  - `resolveSubjectTag_(cfg, jobId, isPriority)`：優先分頁依 `PRIORITY_BUCKET_SIZE`（預設 `0` → `[BASEBALL_PA_NEW]`；`1` → `[BPA_NXXX]`；`>1` → `[BPA_NBXX]`）；舊分頁維持原本 `BUCKET_SIZE` 與 `MAIL_SUBJECT_TAG` 規則。
  - `dispatchRow_()` 郵件內文動態帶入 `sheet_name: <實際來源分頁名>`、`queue_tier: PRIORITY | LEGACY`，並在 `row.youtube_url_2` 非空時一併補帶 `youtube_url_2: <URL>`。
- **維運輔助函式雙分頁化**：同步升級 `pilotDispatchOne()`（優先試點新賽）、`showQueueSummaryAlert()`（分別顯示新賽優先分頁與舊賽批次分頁進度統計）、`requeueTimeoutJobs()`（同時掃描兩分頁，將 `attempts < 3` 之 `TIMEOUT_CHECK` 重設回各自分頁 `PENDING`）。

#### B. `baseball-pa-batch-dispatcher/SKILL.md` 與 Gmail Monitor 配額配置
- **Skill 調整重點**：在 Step 2、3、4、6 明確區分「Google 試算表檔名 `baseball_pa_batch_queue`」與「工作表分頁名 `sheet_name`（舊賽 `baseball_pa_batch_queue`、新賽 `new_games_queue`）」，強制所有任務狀態鎖定與成果回寫（`RUNNING` / `DONE` / `NEEDS_REVIEW` / `FAILED`）寫回郵件指定的 `sheet_name` 分頁，而 `CONSECUTIVE_FAILS` 永遠寫回 `CONFIG` 分頁；同時支援讀取 `youtube_url_2`。調整後以 `batch_orchestrator/scripts/package_skills.py` 驗證並重新打包 `dist/baseball-pa-batch-dispatcher.zip`。
- **Gmail Monitor 25 條名額配置**：
  - 預設 **`PRIORITY_BUCKET_SIZE = 0`**：在 Gemini App 預建 **1 條常駐 `[BASEBALL_PA_NEW]` 監控**（佔 1/25 名額，提示詞範本收錄於 `RUNBOOK_DEPLOY_AND_PILOT.md` 情境 E），免除每週手動建監控；
  - 剩餘 **24 條名額**繼續給舊比賽 `[BPA_GXXX]` 波次使用；
  - 若未來希望每場新比賽也完全獨立全新對話串，隨時將 `CONFIG!PRIORITY_BUCKET_SIZE` 熱切為 `1` 並設定 `PRIORITY_WAVE_END_JOB_ID`（如 `N005`），無須修改任何程式碼。

#### C. `batch_queue_enqueue.py` 與 `CONFIG` 協調契約
- **嚴禁覆蓋人工暫停與熔斷**：兩分頁共用同一 Google AI Pro 額度池；當 `CONFIG!STATUS` 為 `PAUSED` 或 `AUTO_PAUSED` 時，兩分頁一律同時停機，`batch_queue_enqueue.py` **只追加 `PENDING` 新列**並於日誌與 Step Summary 輸出提醒，絕不擅自將 `STATUS` 改回 `ACTIVE`。
- **新賽入列不受舊波次上限限制**：寫入 `new_games_queue` 時，不受 `WAVE_END_JOB_ID` 與 `LEGACY_QUEUE_STATUS = WAVE_PAUSED` 阻擋；僅當使用者手動將目標切為 `baseball_pa_batch_queue` 且新增 `G` 編號超過 `WAVE_END_JOB_ID` 時，才輸出 `[INFO]` 提示待更新波次上限。
- **`COMPLETED` 安全自動喚醒（選配 `--reactivate-completed`）**：僅在 `CONFIG!STATUS == 'COMPLETED'` **且** `CONFIG!PRIORITY_BUCKET_SIZE == 0`（已啟用常駐單一 `[BASEBALL_PA_NEW]` Gmail Monitor 模式）時，寫入新場次後才自動將 `STATUS` 設回 `ACTIVE`，由每 30 分鐘巡檢接手自動插隊派工。

### 3.4 新增與調整模組介面

#### [NEW] `src/batch_queue_enqueue.py`（CI 與本機共用）

核心函式：
- `build_sheets_service(creds=None)`：建置 Google Sheets API v4 客戶端。
- `read_sheet_queues_and_config(sheets_service, spreadsheet_id, target_sheet=None) -> tuple[dict[str, Any], str, list[dict[str, Any]], list[dict[str, Any]], int]`：讀取 `CONFIG`、解析目標分頁（預設 `CONFIG!PRIORITY_QUEUE_SHEET` 或 `new_games_queue`，支援 CLI 覆寫）、**同時讀取 `new_games_queue` 與 `baseball_pa_batch_queue` 兩分頁所有既有列供聯集去重**，並依目標分頁前綴（`N` 或 `G`）計算下一可用編號。
- `detect_enqueue_candidates(db_path, existing_rows, *, manifest_dir=..., since_date=None, backfill_match_ids=None, parse_only=False) -> list[dict[str, Any]]`：執行 6 項條件篩選與 `match_events.py` 禮貌驗證（`existing_rows` 為跨雙分頁聯集列）。
- `format_queue_row(candidate, next_job_id, delimiter=",") -> list[str]`：組裝對齊 `A`–`P` 的 16 欄寫入列。
- `append_queue_rows(sheets_service, spreadsheet_id, sheet_name, rows) -> int`：透過 `spreadsheets.values.append`（`USER_ENTERED` / `INSERT_ROWS`）僅於目標分頁尾端安全追加，絕不覆寫進行中列。
- `sync_new_matches_to_sheet(...) -> dict[str, Any]`：總入口，支援 `--target-sheet`、`--dry-run`、`--since`、`--backfill-match-ids`、`--reactivate-completed`、`--write-step-summary`。

#### [MODIFY] `scripts/setup_google_oauth.py`（OAuth Scope 升級）

- 於 `DRIVE_SCOPES` 與 `SCOPES` 新增 `"https://www.googleapis.com/auth/spreadsheets"`。
- 提示使用者於 Google Cloud Console 啟用 **Google Sheets API**，重跑 `.venv\Scripts\python.exe scripts/setup_google_oauth.py --mode drive --write-env` 更新 `.env` 及 GitHub Secret `GOOGLE_REFRESH_TOKEN`，並新增 Secret `GDRIVE_BATCH_QUEUE_SHEET_ID = 1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M`。
- *(選填)* 可複用 `scripts/export_match_links.py` 的歸併與 URL 解析規則（建議一併將其納入 Git 版控，消除工作區未追蹤狀態）。

---

## 四、功能 2 詳細技術設計：多段精華影片無損合併與防誤傳加固

### 4.1 兩種未合併目錄型態與三種分段檔名規範

`stage3_lossless_segment.py` 產出之分段影片包含三種合法命名格式：
1. 單打席：`_part10_PA05.mp4`
2. 超大打席拆分（`> 6.2 MB`）：`_part01_PA01a.mp4`、`_part02_PA01b.mp4`
3. 多打席打包組合：`_part01_PA01-PA04.mp4`

統一共用正則（匯出供 `src/highlights_merge.py` 與 `src/highlights_sync.py` 共同引用）：

```python
_SEGMENT_VIDEO_RE = re.compile(
    r"_part(\d+)_PA(\d+)(?:[a-z]|-PA\d+)?\.(mp4|mov|mkv|m4v)$",
    re.IGNORECASE,
)
```

| 項目 | 型態 A（標準分段目錄） | 型態 B（根目錄散落碎段） |
| :--- | :--- | :--- |
| **分段存放位置** | `{folder}/mp4_segments/*_part*.mp4` | `{folder}/*_part*.mp4`（直接位於場次根目錄） |
| **現有代表場次** | 5 場（`20260403_8087`、`20260411_8161`、`20260502_8360`、`20260502_8362`、`20260502_8363`） | 1 場（`20260405_8096_...`，105 支碎段） |
| **合併成品位置** | `{folder}/{folder_name}.mp4` | `{folder}/{folder_name}.mp4` |
| **合併後分段處置** | 原地保留於 `mp4_segments/`（不刪除） | 驗收通過後自動收攏移入 `{folder}/mp4_segments/`（連同 `concat_list.txt` 與 `segments_manifest.json`，不刪除） |

### 4.2 [NEW] `src/highlights_merge.py` 核心技術設計（本機 ＋ Drive API 雙模式）

1. **冪等跳過**：若場次根目錄或 `uploaded/` 子資料夾已有任何「非分段主影片檔」（副檔名屬於 `KNOWN_VIDEO_EXTENSIONS` 且不符合 `_SEGMENT_VIDEO_RE`），預設 `[SKIP]` 跳過（僅在 `--force` 時重建）。
2. **落地完整性／穩定性閘門**：
   - 若存在 `pa_clips_manifest.json`，驗證 JSON 合法且 `clips` 非空；
   - 若存在 `segments_manifest.json`，逐一核對 `segments[].filename` 全數存在且 `size > 0`（**缺段立即中止報錯，絕不產出缺打席殘片**）；
   - 本機監控情境下可選啟用穩定檢查（最新修改時間距今 `>= 60s` 避免 Drive 桌面版同步中途讀取）。
3. **三層權威排序演算法（`resolve_segment_order()`）**：
   1. **第一順位 `segments_manifest.json`**：依 `int(seg["part"])` 數值嚴格排序並檢核全數存在；
   2. **第二順位 純文字 `concat_list.txt`**：明確忽略 `.gdoc` 捷徑，UTF-8 / `utf-8-sig` 解析每行 `file '...'`，僅擷取 `Path(raw).name` 對應同目錄真實檔案（規避 Linux `/tmp/...` 路徑與編碼亂碼）；
   3. **第三順位 自然數值檔名排序**：依 `(int(part_num), int(pa_num or 0), sub_letter, filename)` 排序，根治超過 99 段（105 段、149 段）時字典序將 `part100` 排在 `part10` 前的錯誤。
4. **無損合併 ＋ 重編碼備援 ＋ `ffprobe` 驗收閘門 ＋ 原子落地**：
   - 於暫存目錄產生 UTF-8 無 BOM 安全 `concat_list.txt`（絕對路徑＋單引號跳脫）。
   - 優先無損串流合併：
     ```bash
     ffmpeg -hide_banner -y -f concat -safe 0 -i <safe_concat_list> -c copy -movflags +faststart <tmp_output>
     ```
   - 遇串流參數不一致失敗時，自動回退重編碼（可透過 `--no-reencode-fallback` 關閉）：
     ```bash
     ffmpeg -hide_banner -y -f concat -safe 0 -i <safe_concat_list> -c:v libx264 -preset fast -crf 20 -pix_fmt yuv420p -c:a aac -b:a 128k -ar 44100 -ac 2 -movflags +faststart <tmp_output>
     ```
   - **`ffprobe` 強制驗收**：`size > 0`、同時具 `video` 與 `audio` 串流、合併後總長與分段加總誤差 `<= max(5.0s, total_sec * 0.02)`。
   - 先寫入 `.{folder_name}.merging.tmp.mp4`，通過驗收後再以 `os.replace()` 原子改名為 `{folder_name}.mp4`（避免 Drive 桌面版同步半成品）。
5. **來源保留與型態 B 自動收攏（決策 4）**：
   - 本機／Colab 掛載模式：使用 `shutil.move()` 將根目錄碎段、`concat_list.txt`、`segments_manifest.json` 移入 `mp4_segments/`。
   - Drive API 模式：查詢或建立同層 `mp4_segments/`，使用 `files().update(addParents=..., removeParents=...)` 執行雲端零流量搬移；並將合併完成之 `{folder_name}.mp4` 回傳給 `highlights_sync.py` 直接接續上傳 YouTube（或於 `merge_only` 模式下僅上傳回 Drive 根目錄）。
6. **Colab / Drive FUSE 防雷兩段式本機暫存（`--stage-local-dir <path>` 與 `--max-folders <N>`）**：
   - Google Drive 掛載點（`/content/drive/MyDrive/...`）屬於網路 FUSE 檔案系統，不可直接讓 `ffmpeg` 原地讀取 100+ 支碎段（極慢，且容易觸發 `OSError: [Errno 5]` 或 API 限流）。
   - 啟用 `--stage-local-dir /content/merge_stage` 時採**逐場兩段式流程**：
     1. 將目標場次分段檔批次複製至 Colab 本機高速 SSD（`/content/merge_stage/{folder_name}/`）；
     2. 於本機 SSD 產生安全 `concat_list.txt`、執行 `ffmpeg -c copy`（與重編碼備援）並通過 `ffprobe` 驗收；
     3. 將單一合併成品先寫回 Drive 暫存名 `.{folder_name}.merging.tmp.mp4`，完整寫入後再以 `os.replace()` 原子改名為 `{folder_name}.mp4`；
     4. 確認成品落地後，再將型態 B 散落碎段與 `concat_list.txt`、`segments_manifest.json` 移入 Drive 同層 `mp4_segments/`；
     5. `finally` 立即清空該場 `/content/merge_stage/{folder_name}/` 本機暫存目錄（避免連續處理多場導致 Colab 磁碟爆滿）。
   - 搭配 `--max-folders <N>` 可限制單次批次處理場次數（預設不限制），方便分批驗收。
7. **常用 CLI 指令範例**：
   ```powershell
   # 1. 預覽全體 highlights 目錄中待合併場次（零寫入）
   .venv\Scripts\python.exe src/highlights_merge.py --local-dir "G:\我的雲端硬碟\pirates_baseball\highlights" --scan-subfolders --dry-run

   # 2. 合併單場型態 B（驗收後自動收攏 105 支碎段至 mp4_segments/）
   .venv\Scripts\python.exe src/highlights_merge.py --local-dir "G:\我的雲端硬碟\pirates_baseball\highlights\20260405_8096_BH_M_mE5vsA_【臺中U10_大聯盟】G15_東螺犀_vs_台中小海盜(白)A"

   # 3. 批次合併全體未合併場次（含現有 6 場）
   .venv\Scripts\python.exe src/highlights_merge.py --local-dir "G:\我的雲端硬碟\pirates_baseball\highlights" --scan-subfolders

   # 4. 雲端 Drive API 模式合併指定子資料夾
   .venv\Scripts\python.exe src/highlights_merge.py --subfolder "20260411_8161_4tHNXQOtV9c_【臺中U8】G9_台中小海盜(黑)_vs_台中小洋基"

   # 5. Colab 免費 CPU 掛載 Drive 批次合併（兩段式本機暫存避開 FUSE，限量 10 場）
   python src/highlights_merge.py --local-dir "/content/drive/MyDrive/pirates_baseball/highlights" --scan-subfolders --stage-local-dir "/content/merge_stage" --max-folders 10
   ```

### 4.3 [MODIFY] `src/highlights_sync.py`（P0 防誤傳碎段加固與雲端補位）

1. **碎段防誤傳過濾（必做）**：匯入 `src.highlights_merge.is_segment_video_filename`，於 `list_drive_highlight_files()` 與 `list_local_highlight_files()` 中凡命中碎段命名規則者一律跳過不列入待上傳清單，並印出 `[WARN] 略過疑似分段碎段影片：{label}`。
2. **選配雲端自動補位合併**：新增 `--auto-merge` CLI 參數（預設 `False` 向下相容，在 `sync-highlights.yml` 預設傳入）；在列舉待上傳影片前先呼叫 `highlights_merge` 處理未合併場次。
3. **選配回寫 Sheet 延伸欄（雙分頁聯掃）**：新增 `--writeback-sheet`（搭配 `GDRIVE_BATCH_QUEUE_SHEET_ID`），上傳成功後優先掃描 `new_games_queue`、次掃 `baseball_pa_batch_queue`，將 `yt_highlight_url` 與 `merge_status=MERGED_UPLOADED` 寫回實際命中分頁對應列之 `Q` / `R` 欄。

### 4.4 [NEW] `notebooks/colab_highlights_merge.ipynb`（通道 B：Colab 免費 CPU 雲端一鍵批次合併）

- **定位與平台限制說明**：
  - `ffmpeg -f concat -c copy` 僅做無損串流封裝，**不需要 GPU**，在 Colab 使用**免費標準 CPU Runtime（消耗 0 GPU 運算單元）**即可高速執行。
  - 由於一般消費版 Colab（Free / Pro / Pro+）無內建 Cron 定時排程器，且 `drive.mount()` 需瀏覽器互動式 OAuth 授權（Pro+ 背景執行亦僅延續手動啟動之工作階段），因此**全自動定時／事件排程由通道 A（GitHub Actions）負責**，本 Notebook 專司**歷史補剪期或大量累積時之「免開本機電腦、雲端一鍵批次清倉」**。
- **標準 6 Cell 結構（延續 `notebooks/colab_clips_auto_sync.ipynb` v4 JSON 規範與安全習慣）**：
  1. **Cell 1｜環境自檢**：檢查系統 `ffmpeg` / `ffprobe` 可用性，並明確提示切換為**免費標準 CPU Runtime**（避免誤開 GPU 浪費運算單元）。
  2. **Cell 2｜掛載 Drive 與同步倉庫**：執行 `drive.mount("/content/drive")`，並 `git clone` / `git pull` 最新 `就是棒MWG` 程式碼至 `/content/workspace`。
  3. **Cell 3｜待合併清單預覽（`--dry-run`）**：掃描 `/content/drive/MyDrive/pirates_baseball/highlights`，列出所有待合併的型態 A（`mp4_segments/`）與型態 B（根目錄散落碎段）場次與分段數量。
  4. **Cell 4｜執行批次無損合併**：提供表單參數 `TARGET_SUBFOLDER`（留空＝掃描全體）、`MAX_FOLDERS`、`DRY_RUN`，強制帶入 `--stage-local-dir /content/merge_stage` 執行兩段式本機 SSD 合併、`ffprobe` 驗收、原子寫回 Drive 與型態 B 收攏。
  5. **Cell 5｜*(選配)* 觸發雲端上傳同步**：若設定 `TRIGGER_SYNC_HIGHLIGHTS = True` 且已配置 Colab Secret `GITHUB_PAT`，自動呼叫 GitHub REST API 觸發 `sync-highlights.yml` 接續每日分批上傳 YouTube 與更新戰情看板。
  6. **Cell 6｜FUSE 安全寫回與自動釋放資源**：執行 `os.sync()` → `drive.flush_and_unmount()`（確保所有寫回 Google Drive 不遺失），並依 `AUTO_SHUTDOWN_RUNTIME = True` 呼叫 `runtime.unassign()` 自動釋放執行階段。

---

## 五、既有工作流程與 CI/CD 整合點

### 5.1 `.github/workflows/update-data.yml` 整合

1. 在 `run_pipeline.py` 與 Track M 執行完畢後，新增條件式步驟「偵測新完賽文字紀錄並自動入列 Google Sheet」：
   - 若已完整設定 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`GOOGLE_REFRESH_TOKEN`、`GDRIVE_BATCH_QUEUE_SHEET_ID`，執行（預設讀取 `CONFIG!PRIORITY_QUEUE_SHEET`，寫入 `new_games_queue`）：
     ```bash
     python -u src/batch_queue_enqueue.py --since 2026-12-01 --write-step-summary
     ```
   - 若缺 Secrets、`spreadsheets` scope 未重新授權、或暫時連線失敗，僅輸出 `::warning::`，**絕不阻斷每日賽果更新與戰情看板部署**。
2. 維持既有 `concurrency: group: "data-pipeline", cancel-in-progress: false`。

### 5.2 `.github/workflows/sync-highlights.yml` 整合

1. `workflow_dispatch.inputs` 新增：
   - `auto_merge_segments`（`type: boolean`, `default: true`）
   - `merge_only`（`type: boolean`, `default: false`：**僅執行 Drive API 雲端無損合併與型態 B 收攏並存回 Drive**，不上傳 YouTube、不消耗 `videos.insert` 100 次/日獨立配額與頻道滾動 24 小時上傳上限）
   - `writeback_sheet`（`type: boolean`, `default: false`）
2. 新增安裝 `ffmpeg` 步驟：`sudo apt-get update && sudo apt-get install -y ffmpeg`。
3. 當 `merge_only == true` 時僅執行 `src/highlights_merge.py`（可搭配 `subfolder` 或批次掃描）後直接結束；當 `auto_merge_segments == true` 且非 `manifests_only` / `match_only` / `merge_only` 時，呼叫 `src/highlights_sync.py` 附加 `--auto-merge`（並依輸入透傳 `--writeback-sheet`）。
4. **全自動定時排程選項**：因 GitHub Actions 使用既有 `GOOGLE_REFRESH_TOKEN` 免瀏覽器互動 OAuth，可於 Phase 3 上線後取消 `schedule` 註解（如每 3 小時或每日定時）搭配 GAS 事件觸發，實現 100% 無人值守純雲端排程；並可於大量補剪期間先以 `merge_only` 消化合併、再依預設 `max_uploads=25` 支/輪安全分批上傳 YouTube（遇 `quotaExceeded` / `uploadLimitExceeded` 自動中止保留進度）。

### 5.3 選配事件驅動橋接：`scripts/gas/trigger_sync_highlights.gs`

比照專案既有的 `scripts/gas/trigger_update_data.gs`，提供獨立輕量 Apps Script（可獨立建立或併入既有試算表專案）：
- 定期**雙分頁聯掃**：優先掃描 `new_games_queue`、次掃 `baseball_pa_batch_queue` 中 `status` 為 `DONE` 或 `NEEDS_REVIEW`、且延伸欄 `merge_status` 尚未標記 `MERGED_UPLOADED` 之列。
- 若發現新完成但尚未合併上傳之場次，呼叫 GitHub REST API `workflow_dispatch` 觸發 `sync-highlights.yml`（帶入 `subfolder` 與 `auto_merge_segments=true`、`writeback_sheet=true`），並先於**實際命中的分頁**標記 `merge_status = TRIGGERED`。
- **最終效果**：達成「官網出文字紀錄 → CI 自動入列 `new_games_queue` (`PENDING`, `N001+`) → `Code.gs` 優先插隊寄信 `[BASEBALL_PA_NEW]` → Gemini App 常駐 Gmail Monitor 呼叫 `baseball-pa-batch-dispatcher` ＋ `baseball-pa-highlight-clipper-gemini-vm` → 寫回 `new_games_queue` `DONE` → GAS 觸發 `sync-highlights.yml` → 自動合併、上傳 YouTube、同步 Track M 與部署 GitHub Pages」**100% 純雲端零人工閉環**。

### 5.4 預計新增與修改檔案總表

#### A. Phase 0：線上 Google Sheet 與 `baseball-pa-highlight-clipper-gemini-vm` 配套升級

| 目標位置 | 異動類型 | 職責摘要 |
| :--- | :---: | :--- |
| 線上 Google Sheet：`new_games_queue` 分頁 | `[NEW]` | 新增優先佇列分頁（18 欄標題 `A1:R1`、凍結第 1 列、粗體標題），獨立前綴 `N001+` |
| 線上 Google Sheet：`CONFIG` 分頁 | `[MODIFY]` | 尾端追加 6 個控制參數（保留既有 14 列零異動） |
| `batch_orchestrator/apps_script/Code.gs` | `[MODIFY]` | 跨雙分頁嚴格單工聯檢、`new_games_queue` 優先挑單、`LEGACY_QUEUE_STATUS=WAVE_PAUSED`＋`WAVE_NOTIFIED_LIMIT` 防重複寄信、動態 `sheet_name` / `queue_tier` / `youtube_url_2` 與雙分頁維運函式 |
| `baseball-pa-batch-dispatcher/SKILL.md` | `[MODIFY]` | 明確區分試算表檔名與 `sheet_name` 分頁名，強制依郵件 `sheet_name` 回寫狀態（`CONSECUTIVE_FAILS` 永遠回寫 `CONFIG`）並支援 `youtube_url_2` |
| `batch_orchestrator/templates/CONFIG.csv` | `[MODIFY]` | 同步補齊 6 個新參數與 `MULTI_URL_DELIMITER` |
| `batch_orchestrator/scripts/package_skills.py` | `[MODIFY]` | 同步更新 `expected_keys` 與雙分頁關鍵檢查，並重產 `dist/baseball-pa-batch-dispatcher.zip` |
| `batch_orchestrator/RUNBOOK_DEPLOY_AND_PILOT.md` | `[MODIFY]` | 新增「情境 E：雙分頁優先派發」與 `[BASEBALL_PA_NEW]` 常駐 Gmail Monitor 提示詞範本 |

#### B. Phase 1–3：`就是棒MWG` 專案新增與修改檔案

| 檔案路徑 | 異動類型 | 職責摘要 |
| :--- | :---: | :--- |
| `src/highlights_merge.py` | `[NEW]` | 多段精華影片無損合併引擎（本機＋Drive API 雙模式、支援三種分段檔名、三層排序、`ffmpeg -c copy`＋重編碼備援、`ffprobe` 驗收、原子寫入、型態 B 自動收攏、Colab 防雷 `--stage-local-dir` 與 `--max-folders`） |
| `notebooks/colab_highlights_merge.ipynb` | `[NEW]` | 通道 B：Colab 免費 CPU 雲端一鍵批次合併 Notebook（掛載 Drive＋`--stage-local-dir` 避開 FUSE＋選配 `GITHUB_PAT` 觸發上傳＋`flush_and_unmount`＋自動釋放資源） |
| `src/highlights_sync.py` | `[MODIFY]` | P0 碎段防誤傳過濾（`is_segment_video_filename()`）、選配 `--auto-merge` 與雙分頁聯掃 `--writeback-sheet` |
| `src/batch_queue_enqueue.py` | `[NEW]` | 偵測新完賽有官方文字紀錄場次（含禮貌 `match_events.py` 驗證）、跨雙分頁聯集去重、組裝 16 欄列並透過 Google Sheets API v4 追加至 `CONFIG!PRIORITY_QUEUE_SHEET`（預設 `new_games_queue`，`N001+`） |
| `scripts/setup_google_oauth.py` | `[MODIFY]` | `DRIVE_SCOPES` / `SCOPES` 新增 `https://www.googleapis.com/auth/spreadsheets` 並引導填寫 `GDRIVE_BATCH_QUEUE_SHEET_ID` |
| `scripts/gas/trigger_sync_highlights.gs` | `[NEW]` | *(選配)* 雙分頁聯掃新 `DONE`/`NEEDS_REVIEW` 未合併列，主動呼叫 GitHub API 觸發 `sync-highlights.yml` |
| `.github/workflows/update-data.yml` | `[MODIFY]` | 條件式執行 `src/batch_queue_enqueue.py`（失敗僅警告不阻斷賽果同步） |
| `.github/workflows/sync-highlights.yml` | `[MODIFY]` | 安裝 `ffmpeg`、新增 `auto_merge_segments`、`merge_only` 與 `writeback_sheet` inputs 及全自動排程選項 |
| `docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md` | `[NEW]` | 繁體中文設定與切換指南（Sheets API 啟用、重跑 OAuth 授權、`PRIORITY_BUCKET_SIZE` 熱切換與故障排除） |
| `tests/test_highlights_merge.py` | `[NEW]` | 合併引擎離線單元測試（三種分段命名、三層排序、缺段攔截、型態 B 收攏、`--stage-local-dir` 兩段式暫存與清理、以及 `highlights_sync` 碎段過濾） |
| `tests/test_batch_queue_enqueue.py` | `[NEW]` | 佇列入列單元測試（未完賽排除、內戰歸併、雙段 `youtube_url_2`、跨雙分頁聯集去重、`N001+`/`G171+` 雙前綴、`CONFIG` 狀態不覆蓋保護） |

> [!NOTE]
> **既有系統與鐵則零破壞確認**：
> - 不弱化 `baseball-pa-highlight-clipper-gemini-vm` 核心剪輯管線之 16 道硬卡控（`stage16_official_reconcile.py`）、`count_mismatch` 阻擋機制與 `verify_stream_uniformity()`。
> - **絕不改動線上 `baseball_pa_batch_queue` 分頁既有 `G001`–`G170` 任何資料列**（不影響執行中的 `G074`）及既有 `CONFIG` 14 列數值。
> - 不影響 `就是棒MWG` 專案之 `player_uid` 唯一識別、整數出局數 `outs`、0 局責失防呆、海盜內戰勝負判定、排除 `coach_pitch_888`、Track M `PROTECTED_ALIGN_METHODS` 與 `web/` 純靜態無框架前端。

---

## 六、風險分析與防呆機制（Pitfalls & Mitigations）

| 編號 | 實戰風險 | 嚴重度 | 防呆與緩解機制 |
| :---: | :--- | :---: | :--- |
| 1 | 型態 B 根目錄 105 支碎段被 `highlights_sync.py` 誤傳 YouTube，瞬間耗盡每日配額 | **P0** | `highlights_sync.py` 強制過濾 `is_segment_video_filename()` 並告警；合併驗收後自動收攏至 `mp4_segments/`，雙重防護。 |
| 2 | `batch_queue_enqueue.py` 與 `Code.gs` 同時寫入 Google Sheet 產生競態覆蓋（跨雙分頁） | **P1** | `batch_queue_enqueue.py` **僅透過 `values.append` 於目標分頁尾端新增新列**，絕不修改進行中列；遵守 `PAUSED` / `AUTO_PAUSED`，不擅自覆寫 `CONFIG` 或舊分頁波次狀態。 |
| 3 | 現有 `GOOGLE_REFRESH_TOKEN` 缺少 `spreadsheets` scope 或 GCP 未啟用 Sheets API | **P1** | 提供前置權限檢核與清楚錯誤訊息；`update-data.yml` 設為失敗僅印 `::warning::`，絕不阻斷每日賽果同步。 |
| 4 | 超過 99 段（105 / 149 段）字典序錯亂、誤讀 `concat_list.gdoc`、或漏判 `_partXX_PA01-PA04.mp4` | **P1** | 共用支援三種命名之 `_SEGMENT_VIDEO_RE`；三層排序依序採 `segments_manifest.json` 數值 `part` → 純文字 `concat_list.txt`（忽略 `.gdoc` 只取 basename）→ 自然數值排序。 |
| 5 | 未完賽預掛 `pbp_url` 或 Track M `only` 尚未預抓 `match_events` | **P1** | 雙重確認 `away_score IS NOT NULL AND home_score IS NOT NULL`，並對 `match_events == 0` 候選新場次禮貌呼叫 `match_events.py`（`>= 1.6s`＋快取），事件數 `> 0` 才入列。 |
| 6 | 海盜內戰雙視角、單場多段原片（`multi_video`）或 `G001`–`G170` 歷史場次重複入列 `new_games_queue` | **P2** | `event_key` 歸併內戰雙視角；雙段自動填 `P` 欄 `youtube_url_2`、多段以 `,` 串接 `D` 欄；**跨雙分頁聯集去重**同時比對 `new_games_queue` 與 `baseball_pa_batch_queue` 內 `youtube_url` 與 `youtube_url_2` 之全部 11 碼 ID 及 `official_game_id`。 |
| 7 | 分段尚未上傳／同步完成即觸發合併導致缺段或毀損 | **P1** | 以 Sheet `DONE` / `NEEDS_REVIEW` 為完成訊號，合併前再經 `pa_clips_manifest.json`＋`segments_manifest.json` 逐檔核對、合併後經 `ffprobe` 時長誤差驗收並採 `.merging.tmp.mp4` 原子改名。 |
| 8 | 雙分頁同時有任務執行違反嚴格單工（如 `G074` 與 `N001` 同時跑爆額度） | **P0** | `Code.gs` 的 `inspectActiveAndRecoverStale_` 跨兩分頁聯檢 `RUNNING` / `QUEUED_MAIL`，並共用同一組 `COOLDOWN_HOURS`、`DAILY_CAP`、`CONSECUTIVE_FAILS`、`STATUS`（人工 `PAUSED`／熔斷 `AUTO_PAUSED` 同時停兩分頁）。 |
| 9 | Skill 誤將 `new_games_queue` 任務狀態回寫至 `baseball_pa_batch_queue` | **P1** | `Code.gs` 寄信動態附帶 `sheet_name` 與 `queue_tier`；Phase 0 同步升級 `baseball-pa-batch-dispatcher/SKILL.md` 與 `[BASEBALL_PA_NEW]` 監控提示詞範本，強制依 `sheet_name` 讀寫分頁（`CONSECUTIVE_FAILS` 永遠回寫 `CONFIG`）。 |
| 10 | 舊分頁達 `WAVE_END_JOB_ID` 時誤殺新賽自動派發，或每 30 分鐘重複寄送 `[WAVE_DONE]` | **P1** | 雙分頁模式下達波次上限僅寫入 `LEGACY_QUEUE_STATUS=WAVE_PAUSED` 並以 `WAVE_NOTIFIED_LIMIT` 防重複寄信，**維持全域 `STATUS=ACTIVE`** 確保 `new_games_queue` 可持續自動插隊。 |
| 11 | Colab 直接對 `/content/drive`（FUSE）執行 `ffmpeg concat` 導致極慢、`OSError: [Errno 5]`、或結束未同步遺失寫回 | **P1** | 強制採 `--stage-local-dir /content/merge_stage` 兩段式本機 SSD 合併、`os.replace()` 原子改名與單場完成即清空暫存；Notebook 結束前必跑 `os.sync()` ＋ `drive.flush_and_unmount()` ＋ `runtime.unassign()`。 |
| 12 | 歷史補剪期大量場次產出若與 YouTube 上傳綁死，受 `videos.insert` 獨立配額（100 次/日、1 unit/次）、頻道滾動 24 小時動態上傳上限與單次 CI 執行時間限制，易導致大量未合併分段堆積 | **P2** | `sync-highlights.yml` 增設 `merge_only` 純合併排程，並提供 Colab 免費 CPU Notebook 一鍵大量批次合併，將「無損合併回存 Drive」與「分批上傳 YouTube（預設 `max_uploads=25`）」徹底解耦。 |

---

## 七、分階段實作路線圖與強制驗證計畫

### Phase 0：雙分頁優先派發基礎設施就緒（線上 Sheet ＋ `Code.gs` ＋ `dispatcher Skill`）
- **實作範圍**：
  1. 透過 `gsheets` CLI 於線上試算表 `1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M` 新增 `new_games_queue` 分頁（18 欄標題 `A1:R1`、凍結第 1 列與粗體標題），並於 `CONFIG` 尾端追加 6 個控制參數（保留既有 14 列與 `baseball_pa_batch_queue` 資料列完全不動）。
  2. 更新 `baseball-pa-highlight-clipper-gemini-vm` 之 `Code.gs`、`baseball-pa-batch-dispatcher/SKILL.md`、`templates/CONFIG.csv`、`scripts/package_skills.py`、`RUNBOOK_DEPLOY_AND_PILOT.md`（情境 E），並執行 `package_skills.py` 重產 `dist/baseball-pa-batch-dispatcher.zip`。
- **雲端人工部署 3 步驟與驗收**：
  1. 將新版 `Code.gs` 貼回試算表 Apps Script 並儲存，於 `⚾ 棒球批次派工 → 檢視佇列進度統計` 確認同時顯示新賽與舊賽雙分頁進度；
  2. 上傳新打包的 `dist/baseball-pa-batch-dispatcher.zip` 至 Gemini App；
  3. 於 `gemini.google.com/scheduled` 建立 1 條常駐 `[BASEBALL_PA_NEW]` Gmail Monitor（佔 1/25 名額），並以單筆測試 `N001`（`PENDING`）驗證優先插隊舊賽（如跳過 `G075`）且正確回寫 `new_games_queue`。

### Phase 1：多段精華無損合併、Colab 批次 Notebook 與 P0 碎段防誤傳（建議優先落地）
- **實作範圍**：新建 `src/highlights_merge.py`（含 `--stage-local-dir` 與 `--max-folders`）、新建 `notebooks/colab_highlights_merge.ipynb`、修改 `src/highlights_sync.py` 加入碎段防呆與 `--auto-merge`、新建 `tests/test_highlights_merge.py`。
- **實機驗收**：
  1. 對 `G:\我的雲端硬碟\pirates_baseball\highlights` 執行 `--dry-run` 確認精準偵測 5 場型態 A ＋ 1 場型態 B（共 6 場）；
  2. 先單場試跑型態 B `20260405_8096_...`（確認 105 支正確排序合併、通過 `ffprobe` 驗收並自動收攏至 `mp4_segments/`），再批次合併其餘 5 場型態 A；
  3. **Colab 免費 CPU Runtime 驗收**：開啟 `notebooks/colab_highlights_merge.ipynb` 驗證 `--dry-run` 與 `--stage-local-dir /content/merge_stage` 批次合併（含型態 B 105 支碎段收攏與 `flush_and_unmount()` 安全寫回）；
  4. 執行 `src/highlights_sync.py --local-dir ... --scan-subfolders --dry-run` 確認零碎段誤判。

### Phase 2：新場次自動入列 `new_games_queue`（跨雙分頁聯集去重）
- **實作範圍**：升級 `scripts/setup_google_oauth.py` 補上 `spreadsheets` scope、新建 `src/batch_queue_enqueue.py`（預設寫入 `CONFIG!PRIORITY_QUEUE_SHEET` = `new_games_queue`，`N001+`）與 `tests/test_batch_queue_enqueue.py`、更新 `.github/workflows/update-data.yml` 與 `docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md`。
- **驗收**：於 Google Cloud Console 啟用 Sheets API 並更新 Secret 後，先跑 `src/batch_queue_enqueue.py --since 2026-12-01 --dry-run`，確認精準跨雙分頁排除 `G001`–`G170` 已存在場次與未完賽場次，新場次編號由 `N001` 起編且不產生重複列。

### Phase 3：雲端自動合併觸發與全閉環驗收
- **實作範圍**：更新 `.github/workflows/sync-highlights.yml`（安裝 `ffmpeg`、`auto_merge_segments`、`merge_only`、`writeback_sheet` 與全自動定時排程選項），新增選配雙分頁聯掃之 `scripts/gas/trigger_sync_highlights.gs`。
- **端到端實機驗收**：以 1 場真實新比賽驗證「官網發布文字紀錄 → `update-data.yml` 自動入列 `new_games_queue` (`PENDING`, `N001`) → `Code.gs` 優先插隊寄信 `[BASEBALL_PA_NEW]` → 常駐 Gmail Monitor 呼叫 `baseball-pa-batch-dispatcher` ＋ `baseball-pa-highlight-clipper-gemini-vm` → Drive 落地分段並回寫 `new_games_queue` `DONE` → `sync-highlights.yml` 自動無損合併、上傳 YouTube（`unlisted`）、回寫 `Q`/`R` 欄、同步 Track M 與部署 GitHub Pages」。

### 強制驗證閘道（`AGENTS.md` ＋ 雙分頁與 Notebook 檢核）

每完成一個 Phase 的程式碼修改，必須依序執行並全數通過以下對應指令：

```powershell
# Phase 0：雙分頁派工器驗證與線上試算表唯讀核驗
python "C:\Users\chinl\OneDrive\文件\baseball-pa-highlight-clipper-gemini-vm\batch_orchestrator\scripts\package_skills.py"
gsheets readonly list-sheets 1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M
gsheets readonly read 1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M "CONFIG!A1:C30"
gsheets readonly read 1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M "new_games_queue!A1:R5"

# Phase 1–3：Notebook v4 JSON 合法性檢查與離線單元測試
.venv\Scripts\python.exe -m json.tool notebooks/colab_highlights_merge.ipynb > $null
.venv\Scripts\python.exe -m pytest tests/test_highlights_merge.py tests/test_highlights_sync.py tests/test_highlights_match.py tests/test_batch_queue_enqueue.py -v

# Phase 1–3：後端強制驗證閘道
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
```

*(本整合計畫未修改 `web/` 前端程式碼；若未來實作過程中同步更動前端型別契約，必須額外執行 `cd web && npm run typecheck && npm test && npm run build` 與 `npx modern-web-guidance@latest legacy-scan ./web/src`。)*
