# 台中小海盜棒球數據庫 — 系統架構與資料流程總覽 (ARCHITECTURE.md)

> **更新日期**：2026-12-23  
> **專案根目錄**：`c:\Users\chinl\OneDrive\文件\就是棒MWG`  
> **配套文件**：完整檔案清單與行數統計請參閱 [PROJECT_FILES.md](PROJECT_FILES.md)；開發規範與強制驗證閘道請參閱 [AGENTS.md](AGENTS.md)；精華自動上傳設定請參閱 [docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md](docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md)；新賽事自動入列 Google Sheet 與 Gemini 精華自動化設定請參閱 [docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md](docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md) 與 [IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md](IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md)。

本文件以系統架構與端到端資料流視角，完整記錄「台中小海盜棒球數據庫」的五大子系統、跨專案 Google Sheet 三頁雙佇列自動派工閉環、三通道多段精華無損合併與防誤傳機制、多軌影片定位演算法、雲端自動化與 Serverless GPU 排程、MWG 1.0 靜態前端分層，以及 SQLite 資料庫 Schema（16 資料表 ＋ 2 生涯統計 Views）。

---

## 一、系統高層總覽（End-to-End Architecture）

專案針對「台中就是棒社區棒球聯賽 (2024–2026)」台中小海盜隊（U8 / U10 / U12 / U15）建構全自動化、零後端伺服器維運成本之數據與影片分析平台，並透過 **Google Sheets API v4 ＋ Google Apps Script ＋ Gemini App Gmail Monitor ＋ Google Drive** 與 `baseball-pa-highlight-clipper-gemini-vm` 剪輯專案串接成純雲端閉環，由五大子系統協同運作：

| 子系統 | 主要入口／模組 | 執行環境 | 核心產出物 | 觸發方式 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 核心賽事數據與賽程影片配對** | `run_pipeline.py`、`src/{discovery,fetch,parse,youtube_sync,youtube_match,verify,export_json}.py` | GitHub Actions / 本機 `.venv` | `data/pirates.db`、`data/youtube_videos.json`、`web/public/data/pirates.json` | 每日 09:41 排程 / GAS (`trigger_update_data.gs`) / 手動 / `update_all.bat` |
| **2. 新賽事入列、三通道精華無損合併與上傳閉環** | `src/batch_queue_enqueue.py`、`src/highlights_merge.py`、`src/highlights_sync.py`、`src/highlights_match.py`、`notebooks/colab_highlights_merge.ipynb` | GitHub Actions / Colab 免費 CPU / GAS / 本機 `.venv` | 線上 Google Sheet `new_games_queue` (`N001+`)、`{folder_name}.mp4`、`data/highlight_videos.json`、`data/gemini_manifests/`、`match_highlights` 表 | `update-data.yml` 條件式入列 / `sync-highlights.yml` 每 3 小時排程 / GAS (`trigger_sync_highlights.gs`) / Colab 一鍵批次 |
| **3. 球員影片片段多軌定位與 GameDay** | `src/match_events.py`、`src/clips_{manifest,scorebug,asr,vlm_fallback,pipeline}.py`、`src/{audit_match_clips,export_pbp_review,export_clips_json}.py` | Track M：輕量 CI；Track A/B/C：GPU / 本機 | `player_video_clips`、`data/review_pages/`、`web/public/gameday/*.html`、`web/public/data/player-clips.json` | CI Track M（預設 `only`） / Modal L4 GPU / Colab / 本機 Vite 外掛 |
| **4. 雲端排程、Serverless GPU 與本機編排** | `.github/workflows/*.yml`、`scripts/{modal_clips_scheduler,cloud_clips_update}.py`、`scripts/gas/trigger_*.gs`、`notebooks/*.ipynb`、`web/vite-plugin-local-clips.ts` | GitHub Actions / Modal / Colab / GAS / 本機 DEV | 推送 `main` 分支、備份快取至 Google Drive、觸發 Pages 部署 | 排程 / `workflow_dispatch` / GAS 事件 / 本機瀏覽器視窗 |
| **5. MWG 1.0 靜態前端戰情看板** | `web/src/{main,types,core,components,views,styles}` | 使用者瀏覽器（GitHub Pages 純靜態託管） | 五大戰情頁籤、URL Query 分享連結、CSV 匯出 | 每次 `main` 分支推送前端或數據異動自動建置部署 |

```mermaid
flowchart TB
    subgraph Sources["外部資料來源與跨專案剪輯層"]
        MS["myscore.games (賽程/攻守/文字紀錄)"]
        YT["YouTube 兩頻道 (比賽原片/精華)"]
        SHEET["線上 Google Sheet 三頁雙佇列 (CONFIG / new_games_queue / baseball_pa_batch_queue)"]
        GEM["跨專案 Code.gs + Gemini Gmail Monitor + 剪輯 Skills"]
        GDRV["Google Drive (pirates_baseball/highlights 分段與 Manifest)"]
        GD_MUSE["Google Drive (Meta Muse 未開賽影片池)"]
    end

    subgraph Pipelines["就是棒MWG 處理層"]
        P1["子系統一：數據爬蟲、改期去重與影片配對 (run_pipeline.py)"]
        P2A["子系統二 A：新賽事入列偵測 (batch_queue_enqueue.py)"]
        P2B["子系統二 B：三通道無損合併 + 上傳 + 去敏同步 (highlights_merge/sync/match)"]
        P3["子系統三：多軌影片定位與 GameDay (clips_pipeline.py)"]
        P4["子系統四：排程與 GPU 編排 (Actions / GAS / Modal / Colab / Vite)"]
    end

    subgraph Storage["版控儲存與靜態產出層"]
        DB["data/pirates.db (16 資料表 + 2 Views)"]
        JSON1["web/public/data/pirates.json"]
        JSON2["web/public/data/player-clips.json"]
        GD_HTML["web/public/gameday/*.html (190 場)"]
        AUDIT["data/review_pages/ (審核 JSON/CSV)"]
        MAN["data/gemini_manifests/ (86 份去敏 Manifest)"]
    end

    subgraph Frontend["前端呈現與部署層"]
        PAGES["GitHub Pages (MWG 1.0 靜態網站)"]
        UI["五大戰情頁籤 + 單場 GameDay 複盤頁"]
    end

    MS --> P1
    YT --> P1
    MS --> P3
    P1 --> P2A
    P2A -->|"append PENDING (N001+)"| SHEET
    SHEET <-->|"優先派發 / 回寫 DONE"| GEM
    GEM -->|"產出分段 mp4 與 Manifest"| GDRV
    GDRV --> P2B
    P2B -->|"上傳精華 unlisted (上限 25)"| YT
    P2B --> MAN
    P2B -.->|"回寫 Q/R 欄"| SHEET
    GD_MUSE --> P4
    MAN --> P3
    P4 --> P1
    P4 --> P2B
    P4 --> P3

    P1 --> DB
    P2B --> DB
    P3 --> DB
    P1 --> JSON1
    P3 --> JSON2
    P3 --> GD_HTML
    P3 --> AUDIT

    DB --> PAGES
    JSON1 --> PAGES
    JSON2 --> PAGES
    GD_HTML --> PAGES
    PAGES --> UI
```

---

## 二、子系統一：核心賽事數據與賽程影片配對管線（`run_pipeline.py`）

`run_pipeline.py` 採用嚴格的階段 0–5 循序管線，支援 `--discover`、`--auto-current`、`--refresh-year`、`--refresh-season`、`--parse-only`、`--force`、`--yt-full` 與 `--skip-youtube`。

```mermaid
flowchart LR
    SEED["種子清單\ndata/海盜隊網頁標題.csv"] --> S0["階段 0：discovery.py\n(選用 --discover)"]
    S0 --> S1["階段 1：fetch.py\n單線程 >=1.5s 禮貌爬蟲"]
    S1 --> CACHE["本地快取\ndata/raw_html/"]
    CACHE --> S2["階段 2：parse.py\n離線解析、player_uid 歸戶、\n出局數 outs 與官網改期去重"]
    S2 --> DB["data/pirates.db"]

    YT["YouTube 兩頻道"] --> YTS["階段 3a：youtube_sync.py\n多層抗 Bot 備援同步"]
    YTS --> YTJ["data/youtube_videos.json"]
    YTJ --> YTM["階段 3b：youtube_match.py\n多維度評分 + 人工覆寫表"]
    HLJ["data/highlight_videos.json"] --> HLM["階段 3c：highlights_match.py\n三層精華賽程配對"]
    YTM --> DB
    HLM --> DB

    DB --> S4["階段 4：verify.py\n強制數據邏輯與外鍵驗算"]
    S4 -->|"通過"| S5["階段 5：export_json.py\n唯讀匯出 pirates.json"]
    S4 -->|"失敗"| STOP["阻斷匯出並以 exit code 1 結束"]
```

### 核心設計紅線與棒球數據不變量
1. **爬蟲安全紅線**：對 `myscore.games` 一律採單線程循序請求、間隔 `>= 1.5` 秒；所有網頁先落地至 `data/raw_html/`，`src/parse.py`（或 `--parse-only`）僅讀本地快取，嚴禁發出網路請求。
2. **球員唯一識別 (`player_uid`)**：優先採 `id:{site_player_id}`，無則採 `{masked_name}_{birth_ym}`，嚴禁僅用遮罩姓名合併數據，精準隔離同隊同名球員（如 `蔡〇宇_2015-11` 與 `蔡〇宇_2017-06`）。
3. **投球局數整數化**：入庫與 JSON 傳輸一律使用整數出局數 `outs = round(float(ip) * 3)`，嚴禁小數局數直接相加；前端一律換算為 `Math.floor(outs / 3).outs % 3`。
4. **0 局責失防呆**：跨季 ERA 合併時累加所有紀錄的 `er` 與 `outs`（含 `outs === 0 && er > 0`），總 `outs === 0` 時 ERA / WHIP / K7 回傳 `null`。
5. **海盜內戰視角判定**：比對勝負必須精準比對 `away_team === team_name` / `home_team === team_name`，並在 `export_json.py` 預判 `pirate_side`，避免白隊對戰黑隊時勝負反置。
6. **排除教練拋打**：排行榜與球員檔案名單一律排除 `player_uid === 'coach_pitch_888'`。
7. **官網改期去重防呆（`src/parse.py` `upsert_team_matches()`）**：同一 `team_id` 與非空 `boxscore_url` 發生改期或時間變更時，採原地更新（保留既有關聯影片）並清理舊鍵殘留列，同時隔離海盜內戰另一隊之視角列。
8. **CI 串接新賽事入列**：`.github/workflows/update-data.yml` 在 `run_pipeline.py` 與 Track M 完成後，條件式執行 `src/batch_queue_enqueue.py --since 2026-12-01 --reactivate-completed --write-step-summary`；若缺 Secrets 或暫時失敗僅輸出 `::warning::`，絕不阻斷每日賽果更新與看板部署。

---

## 三、子系統二：新賽事自動入列、三通道精華無損合併與上傳閉環

本子系統依 [IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md](IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md) 實作，形成零付費 Gemini API（100% 僅消耗 Google AI Pro 訂閱額度）、零瀏覽器模擬登入之純雲端精華自動化管線。

### 3.1 新賽事偵測與三頁雙佇列優先派發（`src/batch_queue_enqueue.py`）

```mermaid
flowchart LR
    DB["pirates.db + match_videos"] --> C6["6 項精準入列檢核\n1. 已完賽有比分 + pbp_url\n2. 已配對 YouTube 原片\n3. 禮貌驗證 match_events > 0\n4. 內戰 event_key 歸併\n5. 跨雙分頁聯集去重\n6. --since 歷史切齊"]
    C6 -->|"values.append (A-P 16 欄)"| NEWQ["new_games_queue\n(優先分頁 N001+)"]
    OLDQ["baseball_pa_batch_queue\n(歷史補剪 G001~G170)"] --> GAS["跨專案 Code.gs\n跨分頁嚴格單工聯檢\n+ 優先挑選 PENDING"]
    NEWQ --> GAS
    CFG["CONFIG 分頁\n(共用配額/熔斷 + 優先參數)"] <--> GAS
    GAS -->|"sheet_name=new_games_queue\n[BASEBALL_PA_NEW]"| M_NEW["常駐 Gmail Monitor (1/25)"]
    GAS -->|"sheet_name=baseball_pa_batch_queue\n[BPA_GXXX]"| M_OLD["舊賽波次 Monitor (24/25)"]
    M_NEW --> SKILL["batch-dispatcher + clipper Skill"]
    M_OLD --> SKILL
    SKILL -->|"依 sheet_name 回寫 DONE / NEEDS_REVIEW"| NEWQ
    SKILL -->|"依 sheet_name 回寫 DONE / NEEDS_REVIEW"| OLDQ
```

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

- **三頁雙佇列與 `CONFIG` 協調契約**：
  - `batch_queue_enqueue.py` **僅透過 `values.append` 於目標分頁尾端追加**（預設寫入 `CONFIG!PRIORITY_QUEUE_SHEET` = `new_games_queue`，`N001+`；手動 `--target-sheet baseball_pa_batch_queue` 補派舊賽則採 `G171+`），絕不覆寫進行中列。
  - 嚴禁覆蓋人工 `PAUSED` 或熔斷 `AUTO_PAUSED`；僅於指定 `--reactivate-completed` 且 `STATUS == COMPLETED` **與** `PRIORITY_BUCKET_SIZE == 0` 時，才自動喚醒為 `ACTIVE`。
  - 舊比賽分頁達 `WAVE_END_JOB_ID` 時僅改標 `LEGACY_QUEUE_STATUS = WAVE_PAUSED`（搭配 `WAVE_NOTIFIED_LIMIT` 防重複寄信），不阻斷新比賽自動插隊。

### 3.2 三通道多段精華無損合併（`src/highlights_merge.py`）與防誤傳加固（`src/highlights_sync.py`）

```mermaid
flowchart LR
    subgraph MergeChannels["三通道互補無損合併 (共用 src/highlights_merge.py)"]
        CHA["通道 A：GitHub Actions\nsync-highlights.yml\n(Drive API v3 + ffmpeg\n支援 merge_only 與自動排程)"]
        CHB["通道 B：Colab 免費 CPU\ncolab_highlights_merge.ipynb\n(drive.mount + --stage-local-dir\n避開 FUSE，0 GPU 成本)"]
        CHC["通道 C：本機 CLI 備援\nsrc/highlights_merge.py --local-dir"]
    end

    GDRV["Google Drive\npirates_baseball/highlights/{folder}/"] --> MergeChannels
    MergeChannels --> MRG["合併核心流程\n1. 完整性/穩定性閘門\n2. 三層權威排序\n3. ffmpeg -c copy (失敗回退重編碼)\n4. ffprobe 驗收 + 原子改名\n5. 型態 B 碎段收攏至 mp4_segments/"]
    MRG -->|"{folder_name}.mp4\n(保留原始分段)"| SYNC["src/highlights_sync.py\n碎段過濾防誤傳 +\n16 MB 分塊下載 +\nResumable Upload (預設上限 25)"]
    SYNC -->|"遇 quotaExceeded 安全中止"| ATOM["原子寫入 data/highlight_videos.json\n並移至 uploaded/"]
    ATOM --> MATCH["src/highlights_match.py\n三層離線配對\n寫入 highlight_videos / match_highlights"]
    SYNC -.->|"--writeback-sheet 雙分頁聯掃"| SHEET_QR["回寫 Google Sheet Q/R 欄\n(yt_highlight_url / merge_status)"]
    GDRV -->|"pa_clips_manifest.json"| SAN["sanitize_manifest_payload()\n白名單欄位去敏"]
    SAN --> MAN_DIR["data/gemini_manifests/\n{video_id}.json + manifest_index.json"]
```

- **兩種目錄型態與三種合法分段命名**：共用 `_SEGMENT_VIDEO_RE` 精準辨識 `_partXX_PAXX.mp4`（單打席）、`_partXX_PAXXa.mp4`（拆分）與 `_partXX_PA01-PA04.mp4`（多打席組合）及歷史 `_segXX`（刻意不誤判純 `_part_2.mp4` 雙段主精華）。**型態 A**（位於 `mp4_segments/`）原地保留；**型態 B**（散落場次根目錄）於驗收通過後自動收攏移入 `mp4_segments/`（永久保留不刪除）。
- **三層權威排序**：依序採用 `segments_manifest.json` 數值 `part` → 純文字 `concat_list.txt`（忽略 `.gdoc` 捷徑並僅取 basename 規避 Linux `/tmp/...` 路徑）→ 自然數值檔名排序（避免 >99 段字典序錯亂）。
- **Colab FUSE 防雷兩段式暫存**：`notebooks/colab_highlights_merge.ipynb`（免費標準 CPU Runtime）強制搭配 `--stage-local-dir /content/merge_stage`，先複製至本機 SSD 合併與 `ffprobe` 驗收，再原子寫回 Drive 並立即清空該場暫存，結束前執行 `os.sync()` ＋ `drive.flush_and_unmount()`。
- **P0 碎段防誤傳與配額防護**：`src/highlights_sync.py` 匯入 `is_segment_video_filename()` 強制過濾碎段，搭配預設 `--max-uploads 25`（依最新 YouTube API 配額調升）與遇 HTTP 403 `quotaExceeded` 安全中止並保留進度。
- **OAuth 雙 Token 最小權限**：`scripts/setup_google_oauth.py` 之 `--mode drive` 採最小 `DRIVE_SCOPES`（含 `drive` ＋ `spreadsheets`，避開單 Token 請求 YouTube 觸發 `invalid_scope`），上傳至品牌帳戶 YouTube 頻道則使用獨立 `--mode youtube` 取得之 `YOUTUBE_REFRESH_TOKEN`。

---

## 四、子系統三：球員影片片段多軌定位、審核與 GameDay 產出

`src/clips_pipeline.py` 採用「**Track M 免三軌快速通道優先 ＋ 傳統 A/B/C 三軌 GPU 引擎備援**」架構，將官網逐打席文字紀錄精準定位至 YouTube 比賽秒數（`start_sec`）。

```mermaid
flowchart TD
    ME["前置：src/match_events.py\n下載並解析 show_record.php / show_text.php\n寫入 match_lineups & match_events"] --> MODE{"--manifest-mode\n(預設 only)"}

    MODE -->|"only / auto 且符合條件"| TM["Track M：src/clips_manifest.py\n(純標準庫、零 GPU、CI 直跑)\n跨片半局拼合 / 同名時序消歧\npre_broadcast 晚開播豁免\nskipped_halves 漏錄保護\n物理空窗內插與跨半局夾擠"]
    MODE -->|"auto 不符合 或 off"| TA["軌道 A：src/clips_scorebug.py\nRapidOCR / WinRT OCR 計分板狀態機\n3 幀多數決清洗 + 出局分桶 + B-S 歸零\n前置緩衝 PA=5s / PITCH=5s / FIELD=12s"]

    TA --> TB["軌道 B-0 & B：src/clips_asr.py\nfaster-whisper 語音轉錄 + 靜音幻覺過濾\n無 Scorebug 半局語音重建\n打擊/投球/守備三通道 DP 精修\n衝突背號 -70 分 + 先發唱名跳過"]
    TB --> CHECK{"存在無 Scorebug 且\nASR 覆蓋 < 50% 盲區?"}
    CHECK -->|"是"| TC["軌道 C：src/clips_vlm_fallback.py\nGemini VLM 3x3 九宮格判讀 + OpenCV +-2s 微調\n(受五道防呆閘門與保護錨點約束)"]
    CHECK -->|"否"| POST

    TM --> POST["統一後處理\n1. 加權 LIS 全局單調性剔除 >30s 倒置\n2. 套用人工最高優先級 player_clip_overrides.csv\n3. 冪等寫入 player_video_clips"]
    TC --> POST

    POST --> AUDIT["src/audit_match_clips.py\n全場時間軸審核\n輸出 data/review_pages/"]
    POST --> GDAY["src/export_pbp_review.py\n複刻逐打席 MWG 網頁 + 精華膠囊\n輸出 web/public/gameday/*.html"]
    POST --> JSON["src/export_clips_json.py\n輸出 web/public/data/player-clips.json"]
```

### 關鍵防護與輔助工具
- **保護錨點（`PROTECTED_ALIGN_METHODS`）**：`gemini_manifest`、`dual_track`、`dual_track_bracket`、`scorebug_anchor`、`scorebug_half_start`、`scorebug_reliever_entry`、`pre_broadcast`、`manual`、`manual_override` 皆不得被軌道 C（VLM）覆寫。
- **VLM 模型鏈與五道寫回閘門**：預設使用 `gemini-3.8-flash`（可經 `GEMINI_VLM_MODEL` 覆寫），備援／升階鏈包含 `gemini-4-hydrogen` 與 `gemini-3.5-flash-lite`；寫回前檢查白名單半局、`matched_by_vlm`、Scorebug 邊界 ±25s、不落入他局與不與保護錨點倒置 `>15s`。
- **歷史片段批次校準備援（`src/import_gemini_manifest.py`）**：保留供非 Track M 原生場次採「只修偏差、不退化」原則冪等寫入 `player_clip_overrides.csv` 與 DB（Track M 上線後在 `sync-highlights.yml` 預設關閉，避免重複覆寫）。
- **海盜內戰防覆寫命名**：`export_pbp_review.py` 一律使用永久穩定檔名 `{league_id}_{site_match_id}_{team_id}.html`，確保內戰雙視角各自保留獨立複盤頁；並採 `_write_text_if_changed()` 忽略純產出時間戳差異。
- **前後端型別同步契約**：後端新增／調整 `align_method` 時，須同步更新 `web/src/types/data.ts`（`ClipAlignMethod`）與 `web/src/views/player-clips.ts`。

---

## 五、子系統四：雲端自動化排程、Serverless GPU 與本機開發更新

專案支援多種自動化／隨選執行通道，最終統一收斂至 `main` 分支，並由 GitHub Pages 完成靜態部署。

```mermaid
flowchart LR
    subgraph Triggers["自動化與隨選執行通道"]
        GAS1["GAS: trigger_update_data.gs\n(補強排程延遲)"] --> W1["GitHub Actions\nupdate-data.yml\n(每日 09:41 + 入列新賽)"]
        GAS2["GAS: trigger_sync_highlights.gs\n(雙分頁聯掃 DONE/NEEDS_REVIEW)"] --> W2["GitHub Actions\nsync-highlights.yml\n(每 3 小時排程 + merge_only)"]
        W3["GitHub Actions\ntrigger-modal-clips.yml\n(手動 dispatch)"] --> MODAL["Modal 兩階段排程\n1. CPU 守門 (每日 09:50)\n2. 按需 L4 GPU Worker"]
        COLAB_GPU["Colab GPU\ncolab_pipeline_runner.ipynb /\ncolab_clips_auto_sync.ipynb"]
        COLAB_CPU["Colab 免費 CPU\ncolab_highlights_merge.ipynb\n(一鍵批次合併)"]
        LOCAL["本機 Vite 開發外掛\nvite-plugin-local-clips.ts\n(僅 127.0.0.1 DEV 模式)"]
    end

    MODAL --> CCU["scripts/cloud_clips_update.py\nWAL 收斂 + 併發衝突防護\n+ rclone copy --update 回寫"]
    COLAB_GPU --> CCU
    COLAB_CPU -.->|"選配 GITHUB_PAT 觸發上傳"| W2

    W1 -->|"實質異動才 commit [skip ci]"| MAIN["GitHub main 分支"]
    W2 -->|"實質異動才 commit [skip ci]"| MAIN
    CCU -->|"不加 [skip ci] 觸發部署"| MAIN
    LOCAL -->|"精準白名單 git push"| MAIN

    W1 -->|"workflow_call"| DW["deploy-web.yml"]
    W2 -->|"workflow_call"| DW
    MAIN -->|"web/** 異動 push"| DW
    DW --> PAGES["GitHub Pages 線上看板"]
```

### 併發控制、省費策略與 GAS 雙觸發器
- **Concurrency 互斥群組**：
  - `data-pipeline`（`update-data.yml` 與 `sync-highlights.yml` 共用，`cancel-in-progress: false`），避免兩支寫回 `data/pirates.db` 的流程互相覆寫。
  - `pages`（`deploy-web.yml`），確保部署順序穩定。
  - `modal-clips-trigger`（`trigger-modal-clips.yml`），防止重複啟動 GPU 任務。
- **`sync-highlights.yml` 雙軌排程與 `merge_only` 解耦**：
  - 已啟用每 3 小時定期排程（`17 */3 * * *`），搭配 `scripts/gas/trigger_sync_highlights.gs` 事件驅動觸發；所有頂層常數與函式皆採 `SYNC_HL_` / `syncHl` 命名隔離，支援併入既有 `Code.gs` 同專案部署（自動預檢 `uploaded/` 避免浪費 Actions 配額）。
  - 支援 `merge_only` 純合併回存 Drive（不消耗 YouTube 上傳配額）、`auto_merge_segments`（預設開啟並帶 `--merge-min-stable-sec 180` 防競態）與 `writeback_sheet`（雙分頁聯掃回寫 `Q`/`R` 欄）。
- **避免 CI 迴圈部署**：GitHub Actions 自動資料提交訊息附加 `[skip ci]`，並改由 `workflow_call` 顯式呼叫 `deploy-web.yml`；Colab／Modal 提交不加 `[skip ci]`，交由 `web/**` 路徑條件觸發部署。
- **Google Colab 雙角色分工**：
  - **GPU Notebook**（`colab_pipeline_runner.ipynb`、`colab_clips_auto_sync.ipynb`）：執行 RapidOCR ＋ Whisper GPU 三軌辨識與 Muse 影片同步。
  - **免費 CPU Notebook**（`colab_highlights_merge.ipynb`）：專司歷史補剪期大量場次的一鍵無損批次合併（0 GPU 運算單元）。
- **Modal 兩階段極致省費架構**：每日台灣時間 09:50 先以 CPU 守門 `dispatch_daily_clips_sync` 零流量比對 Drive 清單，無新片或可走 Track M 時免啟 GPU；僅在需要時喚起 L4 GPU Worker，結束後於 `finally` 以 `rclone copy --update` 回寫快取（嚴禁 `sync/delete`）。
- **本機開發外掛安全隔離**：`web/vite-plugin-local-clips.ts` 透過 `apply: "serve"` 僅在開發模式掛載（限 `127.0.0.1` / `::1`）；搭配 `src/components/local-clips-updater.ts` 於 `import.meta.env.DEV` 動態載入，正式建置會完全 Tree-Shake 移除。

---

## 六、子系統五：MWG 1.0 靜態前端戰情看板架構（`web/`）

前端採用 **Vite ＋ Vanilla TypeScript ＋ Modern Web Guidance (MWG 1.0)**，嚴禁引入重型前端框架，純唯讀載入靜態 JSON（零外部寫入），`vite.config.ts` 設定 `base: "./"` 相容 GitHub Pages 子路徑部署。

```mermaid
flowchart LR
    subgraph StaticData["靜態唯讀資料"]
        PJ["public/data/pirates.json"]
        CJ["public/data/player-clips.json"]
    end

    subgraph Entry["應用入口"]
        MAIN["main.ts\n雙資料載入、路由、主題\n(DEV 動態掛載本地更新窗)"]
    end

    subgraph Core["core/ 狀態與純函式引擎"]
        STORE["store.ts\n全域狀態 <-> URL Query 雙向同步"]
        FILT["filters.ts\n索引、篩選、內戰視角、聚合"]
        STATS["stats.ts\nAVG/OBP/SLG/OPS/ERA/WHIP/K7"]
        CSV["csv.ts\nUTF-8 BOM CSV 下載"]
    end

    subgraph UI["components/ 共用 MWG 元件"]
        HDR["header.ts (主題切換 + DEV 捷徑)"]
        FB["filter-bar.ts (桌面列 / 手機原生 dialog)"]
        TABS["tabs.ts (WAI-ARIA Tabs 鍵盤操作)"]
        TBL["data-table.ts (排序 + 凍結欄 + 拖曳欄序)"]
        CB["player-combobox.ts (IME 安全搜尋)"]
        CHT["charts.ts (Chart.js 樹搖折線圖)"]
        LCU["local-clips-updater.ts (僅 DEV)"]
    end

    subgraph Views["views/ 五大戰情視圖"]
        V1["overview.ts\nTab 1：分隊戰情總覽"]
        V2["leaderboards.ts\nTab 2：投打排行榜"]
        V3["player-profile.ts\nTab 3：球員跨屆成長檔案"]
        V4["opponents.ts\nTab 4：賽程戰果與對手分析\n(含 Gameday 與精華連結)"]
        V5["player-clips.ts\nTab 5：球員影片集合"]
    end

    PJ --> MAIN
    CJ --> MAIN
    MAIN --> STORE
    STORE --> FILT
    STATS --> FILT
    FILT --> Views
    CSV --> Views
    UI --> Views
    LCU -.->|"僅 import.meta.env.DEV"| MAIN
```

### 前端工程規範
- **Baseline Widely available**：支援 Chrome、Safari/iOS WebKit、Firefox、Edge；亮／暗主題採用 Design Tokens（`styles/tokens.css`）與兩態切換；行動端篩選器使用原生 `<dialog closedby="any">` 並附 Safari light-dismiss fallback。
- **中文輸入與無障礙體驗**：`player-combobox.ts` 妥善處理 `compositionstart` / `compositionend` / `isComposing`，防止注音選字誤觸；所有互動元件支援鍵盤焦點與 ARIA 語意。
- **分享網址雙向同步**：`store.ts` 將頁籤、篩選條件、目標 `player_uid` 與 ERA 局數制同步至 URL Query（例如 `?tab=player&uid=蔡〇宇_2015-11&era=7`）。

---

## 七、SQLite 資料庫 Schema（16 資料表 ＋ 2 Views）與驗證閘道

`src/db.py` 初始化時強制開啟 `PRAGMA foreign_keys = ON;`，共包含 16 張資料表與 2 張生涯動態統計 Views（`v_player_career_batting`、`v_player_career_pitching`）。

```mermaid
erDiagram
    leagues ||--o{ teams : "league_id"
    leagues ||--o{ matches : "league_id"
    teams ||--o{ team_rosters : "team_id"
    teams ||--o{ team_batting_stats : "team_id"
    teams ||--o{ team_pitching_stats : "team_id"
    teams ||--o{ matches : "team_id"
    teams ||--o{ match_lineups : "team_id"

    players ||--o{ team_rosters : "player_uid"
    players ||--o{ team_batting_stats : "player_uid"
    players ||--o{ team_pitching_stats : "player_uid"
    players ||--o{ match_lineups : "player_uid"
    players ||--o{ match_events : "batter_uid / pitcher_uid"
    players ||--o{ video_transcript_segments : "matched_uid"
    players ||--o{ player_video_clips : "player_uid"

    matches ||--o{ match_videos : "match_id"
    matches ||--o{ match_lineups : "match_id"
    matches ||--o{ match_events : "match_id"
    matches ||--o{ player_video_clips : "match_id"
    matches ||--o{ match_highlights : "match_id"

    youtube_videos ||--o{ match_videos : "video_id"
    youtube_videos ||--o{ video_scorebug_segments : "video_id"
    youtube_videos ||--o{ video_transcript_segments : "video_id"
    youtube_videos ||--o{ player_video_clips : "video_id"

    highlight_videos ||--o{ match_highlights : "video_id"
```

### 生涯統計 Views
- **`v_player_career_batting`**：依 `player_uid` 跨季聚合打擊原始計數，動態重算 `total_bases`、`calc_avg`、`calc_obp`、`calc_slg`。
- **`v_player_career_pitching`**：依 `player_uid` 跨季聚合投球原始計數與整數 `total_outs`（保留 0 局責失），產出 `ip_baseball`（`X.Y`）、`calc_era_9`、`calc_era_7`、`calc_whip`、`calc_k7`。

### 強制驗證閘道（Verification Gates）

| 變更範圍 | 必跑驗證指令 | 驗證目標 |
| :--- | :--- | :--- |
| Python 解析／入庫／匯出 | `.venv\Scripts\python.exe src/verify.py` | 驗證外鍵、同名隔離、出局數換算、0 局責失保留、海盜內戰視角與排除教練拋打 |
| Python 靜態 JSON 匯出 | `.venv\Scripts\python.exe src/export_json.py` | 重新產出 `web/public/data/pirates.json` 並內建 SQLite Views 基準值 |
| 精華自動化、合併與改期去重 | `.venv\Scripts\python.exe -m pytest tests/test_highlights_merge.py tests/test_highlights_sync.py tests/test_highlights_match.py tests/test_batch_queue_enqueue.py tests/test_phase3_automation.py tests/test_parse_matches.py` | 驗證三層排序、碎段防誤傳、雙分頁聯集去重、workflow/GAS 契約與官網改期原地更新 |
| 影片多軌與 Track M 管線 | `.venv\Scripts\python.exe -m pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_clips_manifest.py` | 離線單元測試與防呆契約驗證 |
| Colab Notebook JSON 語法 | `.venv\Scripts\python.exe -m json.tool notebooks/colab_highlights_merge.ipynb > $null` | 確保 Notebook v4 JSON 結構合法 |
| 前端 `web/` 程式 | `cd web && npm run typecheck && npm test && npm run build` | TypeScript 零錯誤、Vitest 算式與 SQLite Views 一致、Vite 正式打包通過 |
| 前端 MWG 合規檢查 | `npx modern-web-guidance@latest legacy-scan ./web/src` | 確保無過時或不合規之 Web 寫法 |
