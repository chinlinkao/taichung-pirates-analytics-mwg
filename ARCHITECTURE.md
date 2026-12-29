# 台中小海盜棒球數據庫 — 系統架構與資料流程總覽 (ARCHITECTURE.md)

> **更新日期**：2026-12-29  
> **專案根目錄**：`c:\Users\chinl\OneDrive\文件\就是棒MWG`  
> **配套文件**：完整檔案清單與行數統計請參閱 [PROJECT_FILES.md](PROJECT_FILES.md)；開發規範與強制驗證閘道請參閱 [AGENTS.md](AGENTS.md)；GitHub Actions 純 `cookies.txt`＋PO Token 未開賽影片下載方案請參閱 [IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md](IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md)；精華自動上傳設定請參閱 [docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md](docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md)；新賽事自動入列 Google Sheet 與 Gemini 精華自動化設定請參閱 [docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md](docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md) 與 [IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md](IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md)；已上傳精華重切與覆蓋標準作業程序請參閱 [docs/HIGHLIGHTS_RECLIP_SOP.md](docs/HIGHLIGHTS_RECLIP_SOP.md)；跑壘片段分類與三季合輯打包計畫請參閱 [IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md](IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md)；Player Reel（Phase 5 / Phase 3）、雲端剪輯發布、秒數微調與隊友自助方案請參閱 [IMPLEMENTATION_PLAN_PLAYER_REEL.md](IMPLEMENTATION_PLAN_PLAYER_REEL.md)、[IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md](IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md)、[IMPLEMENTATION_PLAN_REEL_TRIM_LITE.md](IMPLEMENTATION_PLAN_REEL_TRIM_LITE.md)、[IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md](IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md) 與 [phase_5_v3_1_statcast_player_reel_spec.md](phase_5_v3_1_statcast_player_reel_spec.md)。

本文件以系統架構與端到端資料流視角，完整記錄「台中小海盜棒球數據庫」的**六大子系統**、跨專案 Google Sheet 三頁雙佇列自動派工閉環、三通道多段精華無損合併與防誤傳機制、多軌影片定位演算法、Player Reel 跨場個人精華與雲端發布自動登記（`build-player-reel.yml` ＋ Colab ＋ `publish_player_reel.py`）、YouTube 章節同步架構、雲端自動化排程、MWG 1.0 六頁籤靜態前端分層，以及 SQLite 資料庫 Schema（16 資料表 ＋ 2 生涯統計 Views）。

---

## 一、系統高層總覽（End-to-End Architecture）

專案針對「台中就是棒社區棒球聯賽 (2024–2026)」台中小海盜隊（U8 / U10 / U12 / U15）建構全自動化、零月費與純靜態承載之數據與影音分析平台，由**六大子系統**協同運作：

| 子系統 | 主要入口／模組 | 執行環境 | 核心產出物 | 觸發方式 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 核心賽事數據與賽程影片配對** | `run_pipeline.py`、`src/{discovery,fetch,parse,youtube_sync,youtube_match,verify,export_json}.py` | GitHub Actions / 本機 `.venv` | `data/pirates.db`、`data/youtube_videos.json`、`web/public/data/pirates.json` | 每日 09:41 排程 / GAS (`trigger_update_data.gs`) / 手動 / `update_all.bat` |
| **2. 新賽事入列、Gemini App 技能派工、三通道精華無損合併與上傳閉環** | `src/batch_queue_enqueue.py`、`gemini_skills/*.zip`、`src/highlights_merge.py`、`src/highlights_sync.py`、`src/highlights_match.py`、`notebooks/colab_highlights_merge.ipynb` | GitHub Actions / Gemini App VM / Colab 免費 CPU / GAS / 本機 `.venv` | 線上 Google Sheet `new_games_queue` (`N001+`)、`{folder_name}.mp4`、`pa_clips_manifest.json`、`data/highlight_videos.json`、`data/gemini_manifests/`、`match_highlights` 表 | `update-data.yml` 條件式入列 / Gmail Monitor 觸發 `gemini_skills/` / `sync-highlights.yml` 每 3 小時排程 / GAS (`trigger_sync_highlights.gs`) / Colab 一鍵批次 |
| **3. 球員影片片段多軌定位與 GameDay** | `src/match_events.py`、`src/clips_{manifest,scorebug,asr,vlm_fallback,pipeline}.py`、`src/{audit_match_clips,export_pbp_review,export_clips_json}.py` | Track M：輕量 CI；Track A/B/C：GPU / 本機 | `player_video_clips`、`data/review_pages/`、`web/public/gameday/*.html` (191 場)、`web/public/data/player-clips.json` | CI Track M（預設 `only`） / Colab / 本機 Vite 外掛 |
| **4. Player Reel 跨場個人精華、雲端發布與 YouTube 章節同步** | `config/*.yaml`、`tools/player_reel/*.py`（含 `registry.py`）、`scripts/{build_highlights_index,build_player_reel,publish_player_reel,check_privacy_hygiene,sync_yt_chapters}.py`、`.github/workflows/build-player-reel.yml`、`notebooks/colab_player_reel_publish.ipynb` | CI（離線索引＋隱私稽核＋雲端發布）；Colab（GPU 剪輯備份）；本機 CLI | `data/segment_durations_manifest.json`、`web/public/data/highlights_index.json`（與分片）、`config/player_reels.yaml`、`"Pirates Player Reels"` 播放清單、`data/yt_chapter_backfill_state.json`、`outputs/reels/` | 本機 DEV 剪輯車複製配方 → Actions / Colab 雲端發布 / 本機 CLI 合成與章節回填 |
| **5. 雲端排程與本機編排** | `.github/workflows/*.yml` (5 支)、`scripts/{cloud_clips_update,unplayed_match_downloader,sync_unplayed_videos_to_drive}.py`、`scripts/gas/trigger_*.gs`、`notebooks/*.ipynb` (4 支)、`muse-unplayed-downloader/`、`web/vite-plugin-local-clips.ts` | GitHub Actions / Colab / GAS / Meta Muse Secure VM / 本機 DEV | 推送 `main` 分支、備份快取與未開賽原片至 Google Drive、觸發 Pages 部署 | 排程 / `workflow_dispatch` / GAS 事件 / Muse Cron 23:30 / 本機瀏覽器視窗 |
| **6. MWG 1.0 六頁籤靜態前端戰情看板** | `web/index.html`、`web/src/{main,types,core,components,views,styles}` | 使用者瀏覽器（GitHub Pages 純靜態託管） | 六大戰情頁籤、跨場連播抽屜、挑片車（DEV 含雲端發布面板）、URL Query 分享連結、CSV 匯出、GA4 流量與頁籤追蹤 | 每次 `main` 分支推送前端或數據異動自動建置部署 |

```mermaid
flowchart TB
    subgraph Sources["外部資料來源與跨專案剪輯層"]
        MS["myscore.games (賽程/攻守/文字紀錄)"]
        YT["YouTube 兩頻道 (比賽原片/精華/章節/Reels 播放清單)"]
        SHEET["線上 Google Sheet 三頁雙佇列 (CONFIG / new_games_queue / baseball_pa_batch_queue)"]
        GEM["跨專案 Code.gs + Gemini Gmail Monitor + gemini_skills/*.zip"]
        GDRV["Google Drive (pirates_baseball/highlights 分段與 Manifest)"]
        MUSE_VM["Meta Muse Secure VM (muse-unplayed-downloader/)"]
        GD_MUSE["Google Drive (pirates_baseball/videos 未開賽影片池)"]
    end

    subgraph Pipelines["就是棒MWG 處理層"]
        P1["子系統一：數據爬蟲、改期去重與影片配對 (run_pipeline.py)"]
        P2A["子系統二 A：新賽事入列偵測 (batch_queue_enqueue.py)"]
        P2B["子系統二 B：三通道無損合併 + 上傳 + 去敏同步 (highlights_merge/sync/match)"]
        P3["子系統三：多軌影片定位與 GameDay (clips_pipeline.py)"]
        P4["子系統四：Player Reel 雙索引、雲端發布登記與章節同步"]
        P5["子系統五：排程與雲端編排 (5 Workflows / GAS / 4 Colab / Vite)"]
    end

    subgraph Storage["版控儲存與靜態產出層 (ADR-01 狀態快照分層)"]
        PTR["data/pipeline_state.json (< 5 KB, Git 版控指標)"]
        DB["data/pirates.db (卸載至 Releases data-latest)"]
        SIDECAR["data/segment_durations_manifest.json (卸載至 Releases data-latest)"]
        JSON1["web/public/data/pirates.json"]
        JSON2["web/public/data/player-clips.json"]
        JSON3["web/public/data/highlights_index.json (+ 分片)"]
        REELS["config/player_reels.yaml (個人精華登記表)"]
        CHAPSTATE["data/yt_chapter_backfill_state.json"]
        GD_HTML["web/public/gameday/*.html (191 場)"]
        AUDIT["data/review_pages/ (193 檔)"]
        MAN["data/gemini_manifests/ (105 份去敏 Manifest)"]
        PRIV["data/private_clip_catalog.json (.gitignore)"]
    end

    subgraph Frontend["前端呈現與部署層"]
        PAGES["GitHub Pages (MWG 1.0 靜態網站)"]
        UI["六大戰情頁籤 + 跨場連播抽屜 + 挑片車 + 🏆 年度個人精華"]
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
    PTR -->|"指標/Releases data-latest"| MUSE_VM
    YT -->|"家裡出口/直連備援"| MUSE_VM
    MUSE_VM -->|"原片 + manifest + csv"| GD_MUSE
    GD_MUSE --> P5
    P5 -.->|"download-unplayed-matches.yml\n(cookies + PO Token)"| GD_MUSE
    MAN --> P3
    P5 --> P1
    P5 --> P2B
    P5 --> P3
    P5 --> P4

    P1 --> DB
    P2B --> DB
    P3 --> DB
    DB --> P4
    MAN --> P4
    GDRV --> P4
    P4 --> SIDECAR
    P4 --> REELS
    REELS --> P4
    P4 --> JSON3
    P4 --> PRIV
    P4 --> CHAPSTATE
    P4 -->|"上傳成片 + Pirates Player Reels + 同步章節"| YT
    P1 --> JSON1
    P3 --> JSON2
    P3 --> GD_HTML
    P3 --> AUDIT

    DB --> PAGES
    JSON1 --> PAGES
    JSON2 --> PAGES
    JSON3 --> PAGES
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
    M_NEW --> SKILL["gemini_skills/\nbaseball-pa-batch-dispatcher.zip\n→ baseball-pa-highlight-clipper-gemini-vm.zip"]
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

- **三頁雙佇列與 `CONFIG` 協調契約**：僅透過 `values.append` 於目標分頁尾端追加（預設 `new_games_queue` `N001+`；手動 `--target-sheet baseball_pa_batch_queue` 補派舊賽則採 `G171+`），絕不覆寫人工 `PAUSED`／熔斷 `AUTO_PAUSED`；舊賽達 `WAVE_END_JOB_ID` 時僅設 `LEGACY_QUEUE_STATUS = WAVE_PAUSED` 不阻斷新賽。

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
    SYNC -->|"遇 quotaExceeded 安全中止"| ATOM["原子寫入 data/highlight_videos.json\n並移至 uploaded/ + 同步新影片章節"]
    ATOM --> MATCH["src/highlights_match.py\n三層離線配對\n寫入 highlight_videos / match_highlights"]
    SYNC -.->|"--writeback-sheet 雙分頁聯掃"| SHEET_QR["回寫 Google Sheet Q/R 欄\n(yt_highlight_url / merge_status)"]
    GDRV -->|"pa_clips_manifest.json"| SAN["sanitize_manifest_payload()\n白名單欄位去敏"]
    SAN --> MAN_DIR["data/gemini_manifests/\n{video_id}.json + manifest_index.json"]
```

- **兩種目錄型態與三種合法分段命名**：共用 `_SEGMENT_VIDEO_RE` 精準辨識單打席、拆分與多打席組合及歷史 `_segXX`（刻意不誤判純 `_part_2.mp4` 雙段主精華）；型態 B 散落碎段驗收後自動收攏移入 `mp4_segments/` 永久保留。
- **三層權威排序**：`segments_manifest.json` 數值 `part` → 純文字 `concat_list.txt`（忽略 `.gdoc` 只取 basename）→ 自然數值檔名排序。
- **Colab FUSE 防雷兩段式暫存**：`notebooks/colab_highlights_merge.ipynb` 強制搭配 `--stage-local-dir /content/merge_stage`，本機 SSD 合併驗收後原子寫回 Drive。
- **OAuth 雙 Token 與共用播放清單 Helper**：`scripts/setup_google_oauth.py` 之 `--mode drive` 採最小 `DRIVE_SCOPES`（含 `drive` ＋ `spreadsheets`），上傳至品牌帳戶使用獨立 `--mode youtube` 取得之 `YOUTUBE_REFRESH_TOKEN`；`src/highlights_sync.py` 另提供共用 `ensure_youtube_playlist()` 供個人精華發布流程自動查找或建立 `"Pirates Player Reels"` 播放清單。

### 3.3 Gemini App 技能封裝包納管架構（`gemini_skills/`）

專案已將部署於 Gemini App 的兩份技能 ZIP 封裝包納入 Git 版控（`gemini_skills/`，詳見 [PROJECT_FILES.md](PROJECT_FILES.md) 3.5.1 節），負責雲端剪輯與單一真相清單 `pa_clips_manifest.json` 產出：

```mermaid
flowchart LR
    MAIL["Gmail Monitor 任務郵件\n[BASEBALL_PA_NEW] / [BPA_GXXX] / [BPA_NXXX]"] --> DISP["外層調度器\nbaseball-pa-batch-dispatcher.zip\n(6 步隔離流程 / 固定單一主模型 / 單指令循序)"]
    DISP -->|"1. 讀寫精準分頁\n2. Drive 冪等防重工\n3. 失敗回寫 CONSECUTIVE_FAILS"| SHEET["Google Sheet 三頁雙佇列\n& CONFIG 熔斷表"]
    DISP -->|"委派單場執行"| CLIP["內層剪輯核心\nbaseball-pa-highlight-clipper-gemini-vm.zip"]
    subgraph ClipperStages["Gemini App VM 多階段剪輯管線 (13 支 scripts/)"]
        direction LR
        S0["Stage 0\n代理/雙模態預篩/半局分段"] --> S1["Stage 1\n波次隔離 Subagent\n純視覺兩段式追蹤"]
        S1 --> S15["Stage 1.5\n跨段驗證 & 3 格總覽圖"]
        S15 --> S16["Stage 1.6\n官方 PBP 16 道硬卡控"]
        S16 --> S2["Stage 2A/2B\n1080p 渲染 / 0.25x 慢動作"]
        S2 --> S3["Stage 3\nDrive 歸檔 & 無損分段"]
    end
    CLIP --> ClipperStages
    S3 -->|"上傳分段 mp4 + pa_clips_manifest.json"| GDRV["Google Drive\npirates_baseball/highlights/"]
```

- **外層與內層職責解耦**：`baseball-pa-batch-dispatcher.zip` 專門處理郵件領單、跨雙分頁精準回寫、單場隔離、Drive 冪等檢查、逾時殘留 `ffmpeg` 清理與熔斷計數；`baseball-pa-highlight-clipper-gemini-vm.zip` 專注媒體處理、官方 `show_text.php` 對帳（16 道硬卡控不可弱化）、高畫質渲染與 `pa_clips_manifest.json` 輸出。
- **與主倉庫銜接邊界**：兩支技能包皆不依賴任何付費外部 API（免 `GEMINI_API_KEY`）；產出落地至 Google Drive 後，即由本倉庫子系統二 B（`src/highlights_merge.py`、`src/highlights_sync.py`）接手無損合併、防誤傳上傳 YouTube、回寫 `Q`/`R` 欄並去敏同步至 `data/gemini_manifests/` 供 Track M 與 Player Reel 消費。

### 3.4 已上傳精華賽事整場重切與覆蓋流程（[docs/HIGHLIGHTS_RECLIP_SOP.md](docs/HIGHLIGHTS_RECLIP_SOP.md)）

當已上傳 YouTube 之精華賽事因截斷、跨棒錯位或 Skill 規則修正需透過 Gemini App Skill 整場重切並覆蓋時，須依 **5 階段閉環 SOP** 操作，避免冪等跳過、舊片殘留或資料庫孤兒列：

```mermaid
flowchart LR
    R0["1. 盤點 4 組 ID\nCONFIG!STATUS = PAUSED\n(如有改 Skill 則更新 .zip)"] --> R1["2. 舊 Drive 資料夾\n改名去掉 RAW_YT_ID\n並移出 highlights/"]
    R1 --> R2["3. Google Sheet 重置\nI=PENDING / J=0\n清空 K/L/M/Q/R"]
    R2 --> R3["4. 本地清理舊紀錄\n移除 JSON 登記＋刪 SQLite 孤兒列\nverify + state_store push + git push"]
    R3 --> R4["5. 切回 ACTIVE 重跑\nsync-highlights.yml 合併上傳覆蓋\n手動刪舊 YT 影片"]
```

- **關鍵防呆紅線**：舊 Drive 資料夾須同時「改名去掉 `<RAW_YT_ID>`」與「移出 `highlights/`」；須先清除 `data/highlight_videos.json`、`data/yt_chapter_backfill_state.json`、`data/gemini_manifests/manifest_index.json` 內舊 ID 並手動刪除 SQLite `highlight_videos` 孤兒列；`data/pirates.db` 與 `data/segment_durations_manifest.json` 嚴格遵守 **ADR-01** 透過 `scripts/state_store.py push`／`verify` 同步至 GitHub Releases，不可直接加入 Git。

---

## 四、子系統三：球員影片片段多軌定位、審核與 GameDay 產出

`src/clips_pipeline.py` 採用「**Track M 免三軌快速通道優先 ＋ 傳統 A/B/C 三軌 GPU 引擎備援**」架構，將官網逐打席文字紀錄精準定位至 YouTube 比賽秒數（`start_sec`）。

```mermaid
flowchart TD
    ME["前置：src/match_events.py\n下載解析 show_record / show_text\n萃取攻守與獨立跑壘(同半局上壘消歧)\n寫入 match_lineups & match_events"] --> MODE{"--manifest-mode\n(預設 only)"}

    MODE -->|"only / auto 且符合條件"| TM["Track M：src/clips_manifest.py\n(純標準庫、零 GPU、CI 直跑)\n跨片/雙段自動拆分 + 局部半局對齊\n跑壘錨點與空窗內插 (PRE_ROLL=5s)\npre_broadcast 豁免 & 漏錄保護"]
    MODE -->|"auto 不符合 或 off"| TA["軌道 A：src/clips_scorebug.py\nRapidOCR / WinRT OCR 計分板狀態機\n3 幀多數決清洗 + 出局分桶 + B-S 歸零\n前置緩衝 PA=5s / PITCH=5s / FIELD=12s"]

    TA --> TB["軌道 B-0 & B：src/clips_asr.py\nfaster-whisper 語音轉錄 + 靜音幻覺過濾\n無 Scorebug 半局語音重建\n打擊/投球/守備三通道 DP 精修\n衝突背號 -70 分 + 先發唱名跳過"]
    TB --> CHECK{"存在無 Scorebug 且\nASR 覆蓋 < 50% 盲區?"}
    CHECK -->|"是"| TC["軌道 C：src/clips_vlm_fallback.py\nGemini VLM 3x3 九宮格判讀 + OpenCV +-2s 微調\n(受五道防呆閘門與保護錨點約束)"]
    CHECK -->|"否"| POST

    TM --> POST["統一後處理\n1. ensure_player_video_clips_schema() (4 類 CHECK)\n2. 加權 LIS 全局單調性剔除 >30s 倒置\n3. 套用人工最高優先級 player_clip_overrides.csv\n4. 冪等寫入 player_video_clips (含 baserunning)"]
    TC --> POST

    POST --> AUDIT["src/audit_match_clips.py\n全場時間軸審核\n輸出 data/review_pages/ (193 檔)"]
    POST --> GDAY["src/export_pbp_review.py\n複刻逐打席 MWG 網頁 + 精華膠囊\n輸出 web/public/gameday/*.html (191 場)"]
    POST --> JSON["src/export_clips_json.py\n輸出 web/public/data/player-clips.json"]
```

- **Track M 局部半局對齊、雙段拆分與 191/191 全覆蓋（`1874c5d`）**：`src/clips_manifest.py` 新增 `_build_concat_segments_if_applicable()` 與 `_map_sec_to_segment()`，讓雙段原片與部分半局場次均能改用 `gemini_manifest` 精準對齊（達成 191/191 已完賽場次 100% 覆蓋、0 場純舊三軌）。
- **孤兒列清理與片長漂移自動重探（`1874c5d`）**：`src/highlights_match.py` 重建配對前會先清空 `match_highlights`、略過 `ignore` 影片並刪除 `highlight_videos` 舊／已忽略孤兒列；`scripts/build_highlights_index.py` 於 `_resolve_folder_segments()` 發現分段異動或分段加總與舊總長誤差 `> 2.0s` 時自動重探 `uploaded/<folder>.mp4`，修復 `ID=62` 片長漂移與超界異常。
- **保護錨點與五道 VLM 閘門**：`PROTECTED_ALIGN_METHODS` 永不被軌道 C 覆寫；`export_pbp_review.py` 採用永久穩定檔名 `{league_id}_{site_match_id}_{team_id}.html` 防止海盜內戰覆寫。
- **前後端型別同步契約**：後端新增／調整 `align_method` 或 `clip_type`（含 `'baserunning'`）時，須同步更新 `web/src/types/data.ts`（`ClipAlignMethod`、`ClipType`）與 `web/src/views/player-clips.ts`。

---

## 五、子系統四：Player Reel 跨場個人精華、雲端發布與 YouTube 章節同步

本子系統依 [IMPLEMENTATION_PLAN_PLAYER_REEL.md](IMPLEMENTATION_PLAN_PLAYER_REEL.md)（Phase 5 v3.2 ＋ Phase 3 規模化擴展）與 [IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md](IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md)（雲端剪輯上傳 YT 雙通道與自動登記）實作，打通「**影音雙索引 → 靜態看板連播與挑片 → 本機或雙雲端剪輯發布 → `"Pirates Player Reels"` 播放清單 ＋ 個人精華自動登記 ＋ YouTube 章節同步**」全閉環。

### 5.1 M0–M4 模組依賴與資料流架構圖

```mermaid
flowchart TD
    subgraph M0["M0：契約、名冊與隱私閘道"]
        MOD["tools/player_reel/models.py\n不可變 clip_id + ReelRecipe v1.1"]
        ROS["tools/player_reel/roster.py\n+ config/{roster_mapping,reel_presets,player_reels}.yaml"]
        HYG["scripts/check_privacy_hygiene.py\ngit ls-files 黑名單 + 反向真名掃描"]
    end

    subgraph M1["M1：雙索引與時長側車 (Phase 3 支援分片)"]
        IDX["scripts/build_highlights_index.py"]
        DUR["data/segment_durations_manifest.json\n(純 basename + 數值時長，進 Git)"]
        PUB["web/public/data/highlights_index.json\n(雙層體積閘道 / 零個資零路徑)\n+ 選配球季分片 highlights_YYYY.json"]
        PRIV["data/private_clip_catalog.json\n(4 型態切片定位，.gitignore)"]
    end

    subgraph M2["M2：跨場個人精華產生器與登記引擎"]
        CAT["tools/player_reel/catalog.py\n查詢、標準化、RBI 解析與配方檔"]
        STG["tools/player_reel/storage.py\nLocalMount / Rclone / GDriveAPI\n(含型態 B 與 uploaded/ 回退) + --prune-cache"]
        MED["probe.py + transcoder.py + graphics.py\n強化指紋 / Fast copy / Showcase 1080p\n--hwaccel 回退 libx264 / 2-pass loudnorm / Pillow 圖卡"]
        ASM["assembler.py + logging_utils.py\n雙軌組裝 + ffprobe 驗收 + JSONL 紀錄"]
        REG["tools/player_reel/registry.py\n真名遮罩淨化 + yt_id 冪等去重\n寫回 config/player_reels.yaml"]
    end

    subgraph M4["M4：YouTube 逐打席章節同步"]
        CH["tools/player_reel/chapters.py\n10s 合併 / <> 清洗 / >=1h / 手動時間戳防撞"]
        SYNCCH["scripts/sync_yt_chapters.py\n(videos.list 50筆批次 + quotaExceeded 即停)"]
        STATE["data/yt_chapter_backfill_state.json\n(單一寫入責任，進 Git)"]
    end

    M0 --> M1
    IDX --> DUR
    DUR -.->|"CI --offline-public-only 位元一致重用"| IDX
    IDX --> HYG
    HYG --> PUB
    IDX --> PRIV

    PRIV --> CAT
    CAT --> STG
    STG --> MED
    MED --> ASM
    ASM --> REG
    REG -->|"更新 config/player_reels.yaml"| IDX
    PRIV --> SYNCCH
    DUR --> SYNCCH
    CH --> SYNCCH
    SYNCCH --> STATE
```

### 5.2 雲端剪輯上傳 YT 雙通道與個人精華自動登記閉環

```mermaid
flowchart TD
    UI["本機 DEV 網頁：精華剪輯車\n點擊「雲端剪輯上傳 YT」\n(enableCloudPublish: import.meta.env.DEV)"] --> PANEL["展開內嵌 #reel-cloud-panel\n自動產生並複製精簡 recipe_json\n(serializeCompactRecipe)"]
    PANEL --> CHA["通道 A：GitHub Actions\nbuild-player-reel.yml\n(複用既有 Secrets + ffmpeg + fonts-noto-cjk)"]
    PANEL --> CHB["通道 B：Google Colab\ncolab_player_reel_publish.ipynb\n(T4/L4 GPU + Drive 掛載 + SSD 快取 + 成片備份)"]

    CHA --> PUBENG["三棲共用發布引擎\nscripts/publish_player_reel.py"]
    CHB --> PUBENG

    PUBENG --> R1["1. 執行期動態重建 private_clip_catalog.json\n(Colab: local / Actions: offline + GDriveAPIBackend 回退)"]
    R1 --> R2["2. assembler.py 剪輯成片\n(Pillow>=10.0.0 + Noto Sans CJK 字型)"]
    R2 --> R3["3. upload_video_to_youtube\n(預設 unlisted・分類 17・嵌入合規章節)"]
    R3 --> R3B["3b. ensure_youtube_playlist('Pirates Player Reels')\n+ add_video_to_playlist (失敗僅 WARN 不中斷)"]
    R3B --> R4["4. registry.py register_player_reel\n(真名遮罩淨化 + 排除教練拋打 + yt_id 冪等置頂)\n寫入 config/player_reels.yaml"]
    R4 --> R5["5. build_highlights_index.py --offline-public-only\n+ check_privacy_hygiene.py"]
    R5 --> R6["6. git commit & push main\n→ deploy-web.yml 部署 GitHub Pages"]
    R6 --> WEB["網站「精華影音剪輯」→\n年度個人精華卡片立即更新"]
```

- **雙雲端通道環境隔離**：
  - **通道 A（GitHub Actions `build-player-reel.yml`）**：執行期透過 `--storage gdrive_api --rebuild-catalog` 動態在暫存空間重建 `private_clip_catalog.json`（絕不提交至 Git），並強化 `GDriveAPIBackend._resolve_entry()` 支援型態 B 根目錄回退與 `uploaded/` 主影片回退。
  - **通道 B（Google Colab `notebooks/colab_player_reel_publish.ipynb`）**：掛載 Drive 後以 `--cache-dir /content/reel_cache` 在本機高速 SSD 轉碼，T4/L4 GPU 自動啟用 `--hwaccel auto`，成片單次備份回 `MyDrive/pirates_baseball/outputs/reels/`。
- **未成年隱私與跨球員合輯登記**：
  - `scope == "player"` 直接登記至 `recipe.player_uid`；`scope == "mixed"` 預設採 `all_participants` 同時登記至所有實際參與球員（排除 `coach_pitch_888`）。
  - 公開寫入 `config/player_reels.yaml` 前強制經 `sanitize_public_reel_title()` 將真名替換為遮罩名並清除禁用路徑字詞，提交前必跑 `scripts/check_privacy_hygiene.py`。

### 5.3 核心契約、雙層體積閘道與隱私紅線
- **不可變 `clip_id` 契約（`tools/player_reel/models.py`）**：打擊 `{match_id}_PA{pa:02d}`（代打 `_B{seq}`）、投球 `_pitching`、守備 `_defense_F{1..9}`（避免同打席多野手撞鍵）、非 PA 事件 `_EV{inning}{T|B}_{event_index:02d}_{role}`；嚴禁使用流水號或中文姓名。
- **時長側車與雙層體積閘道（`scripts/build_highlights_index.py`）**：`data/segment_durations_manifest.json` 僅存相對檔名與數值秒數，確保 CI 與本機產出 100% 位元一致；公開索引 `web/public/data/highlights_index.json` 目前 **805.5 KB**（黃燈 `>1,024 KB`、紅燈硬上限 `<=2,048 KB`），超 200 場可由 `build_season_shards()` 切換球季分片。
- **儲存後端、硬體編碼、智慧構圖與章節同步**：`storage.py` 提供 `LocalMountBackend`、`RcloneBackend`、`GDriveAPIBackend`、三層快取自動失效判定與 `--prune-cache`；`framing.py` 提供 9:16 直式投打捕主審智慧構圖定位；`transcoder.py` 支援 `--hwaccel` 探測與失敗回退 `libx264`；`scripts/sync_yt_chapters.py`（50 筆/次 `videos.list`、10s 合併、`<>` 清洗、手動時間戳防撞、`quotaExceeded` 即停）與 `src/highlights_sync.py` 共用 `tools/player_reel/chapters.py`，並由 `data/yt_chapter_backfill_state.json` 維護單一寫入責任。

### 5.4 YouTube IFrame 跨場連播有限狀態機（`web/src/components/youtube-player.ts`）

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LOADING_API: "開啟抽屜並播放佇列"
    LOADING_API --> LOADING_CLIP: "API Ready"
    LOADING_API --> FALLBACK_LINK: "載入逾時(>8s) / 離線"

    LOADING_CLIP --> PLAYING: "YT.PLAYING (啟動 250ms 守衛)"
    LOADING_CLIP --> AUTOPLAY_BLOCKED: ">1.8s 停在 CUED/UNSTARTED (iOS Safari)"
    LOADING_CLIP --> EMBED_BLOCKED: "YT onError 101/150 (isEmbedBlockedError)"
    LOADING_CLIP --> CLIP_ERROR: "其他 YT onError (如 100)"

    EMBED_BLOCKED --> LOADING_CLIP: "外開 YouTube 秒數或跳下一段"
    AUTOPLAY_BLOCKED --> PLAYING: "使用者點擊播放器 / 繼續播放"
    PLAYING --> PLAYING: "同 yt_id 下一段 seekTo 無縫跳轉"
    PLAYING --> LOADING_CLIP: "跨 yt_id 切換影片"
    PLAYING --> PAUSED: "使用者暫停 / <dialog> close 同步暫停"
    PAUSED --> PLAYING: "繼續播放"
    CLIP_ERROR --> LOADING_CLIP: "自動跳下一段或重試"
    PLAYING --> ENDED: "佇列播放完畢"
    ENDED --> [*]
    FALLBACK_LINK --> [*]
```

### 5.5 剪輯車與播放佇列秒數微調架構（`clip_trims` 前後端端到端閉環）
以 [IMPLEMENTATION_PLAN_REEL_TRIM_LITE.md](IMPLEMENTATION_PLAN_REEL_TRIM_LITE.md) 為基礎，於 `1bd40da` 完整實作並延伸打通 **前端即時預覽 → `ReelRecipe v1.1` 寫入 → 後端獨立快取精準裁切**：

```mermaid
flowchart LR
    subgraph Frontend["前端微調與預覽層 (web/src/)"]
        YTB["youtube-player.ts\n.yt-trim-bar 快調列\n(±2s/±1s + 📍設為起終點 + 300ms 防抖重播)"]
        QTR["highlight-drawer.ts\n佇列原生 details 微調面板\n(expandedTrimIds 保開 / 焦點保留)"]
        STR["core/highlights-store.ts\npirates-reel-clip-trims-v1\nclampClipTrim / resolveClipPlayback\nformatTrimReportText"]
        CRT["reel-cart.ts\n同步總長與微調徽章\n+ 序列化 clip_trims"]
        CPY["core/clipboard-copy.ts\n單一 CommandEvent / click 委派"]
    end

    subgraph Recipe["資料契約 (向下相容)"]
        RCP["ReelRecipe v1.1\nclip_trims?: Record<clip_id, ClipTrimSpec>"]
    end

    subgraph Backend["後端精準裁切層 (tools/player_reel/ & scripts/)"]
        MOD["models.py\nClipTrimSpec (-30~+30s)\nBuildReport.trim_warnings"]
        STG["storage.py\n_trim_cache_tag() 10 碼雜湊獨立快取\n_clamp_trimmed_range() 邊界夾限警示"]
        ASM["assembler.py\n_compute_norm_cache_key() 納入 trim"]
        CLI["build_player_reel.py &\npublish_player_reel.py\n(輸出 [WARN] trim_warnings)"]
    end

    YTB --> STR
    QTR --> STR
    STR -->|"resolvePlayback + 250ms 守衛"| YTB
    STR --> CRT
    QTR --> CPY
    CRT --> CPY
    CRT --> RCP
    RCP --> CLI
    CLI --> MOD
    CLI --> ASM
    ASM --> STG
```

- **邊界與防呆設計**：前後端皆夾限 `start_delta_s` / `end_delta_s` 於 `[-30, +30]` 秒、有效片長至少 `1.0s`；單打席小檔若往前／往後超出可用邊界，由 `_clamp_trimmed_range()` 自動夾限並將提醒寫入 `BuildReport.trim_warnings` 輸出 `[WARN]`（不破壞原快取，亦不覆蓋無微調版切片）。
- **MWG 互動規範**：佇列展開面板採原生 `<details>`（不設互斥 `name` 允許多球對照、`<summary>` 不置標題），剪貼簿複製邏輯統一抽離至 `web/src/core/clipboard-copy.ts`，採單一事件委派路徑（優先 Invoker Commands `CommandEvent`，不支援時退回 `click` 委派＋`legacyCopy`）。

### 5.6 隊友連播分享連結與公開模式送件架構（方案 1 ＋ 方案 2）
依 [IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md](IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md) 已落地第一階段（零後端、零配額風險、零 Secrets 變更）：

```mermaid
flowchart LR
    subgraph Opt1["方案 1：#share_reel= 連播分享連結 (bbf2f2f)"]
        SCART["reel-cart.ts\n🔗 複製連播分享連結\n(buildSharedReelUrl <= 4,000 字元)"] -->|"URL Hash (不進伺服器 Log\n不干擾 ?tab= Query)"| HASH["#share_reel=<base64url>\nSharedReelPayloadV1 { v, t, c, m }"]
        HASH --> OPEN["main.ts\ntryOpenSharedReelFromHash()\n+ hashchange 監聽"]
        OPEN --> RESOLVE["highlights-store.ts\nresolveSharedReelClips()\n(支援分片補載與失效跳過)"]
        RESOLVE --> DRAWER["highlight-drawer.ts\n唯讀分享模式 (isSharedQueue)\n隱藏微調條 / 零污染 localStorage\n「＋ 複製到我的剪輯車」"]
    end

    subgraph Opt2["方案 2：隊友公開模式送件介面 (33d0311)"]
        PUBUI["reel-cart.ts (enableCloudPublish=false)\n隱藏 Python CLI 區塊\n顯示 3 步驟送件卡＋遮罩名提醒"] --> FMT["formatTeammateSubmissionText()\n(含標題/片段數/片長/單行 JSON)"]
        FMT --> COPY["📋 複製精華配方（傳給管理員）\n或 ⬇️ 下載精華配方檔"]
        COPY -.->|"人工傳送"| MAINT["維護者貼入 build-player-reel.yml\n或 Colab → publish_player_reel.py"]
    end
```

- **方案 1 訪客隔離與安全**：採原生 `TextEncoder`/`TextDecoder` URL-safe Base64 承載繁中標題與非零微調偏移（`m`），並限制編碼長度 `MAX_SHARE_REEL_HASH_LENGTH = 4000`、標題 `80` 字、片段 `300` 球。點開分享連結時，抽屜進入唯讀分享模式（`setTrimControlsHidden(true)`、`sharedReadOnlyTrims`），絕不覆寫訪客原本的 `localStorage` 剪輯車與微調狀態。
- **方案 2 雙模式分離**：GitHub Pages 正式版（`enableCloudPublish === false`）不再顯示對一般隊友無意義的本機 Python CLI 指令，改以 `copy-button`（沿用 `bindCopyButtonContainer`）提供 LINE／Email 友善的申請摘要＋單行 `ReelRecipe v1.1` JSON，並與維護者本機 DEV 模式完全隔離。後續若申請量成長，可依計畫書評估導入方案 3A（GitHub Issue 表單＋`approved` 標籤）、方案 3B（Cloudflare Worker＋PIN＋KV 配額鎖）或方案 4（YouTube 公開來源離線剪片工具）。

### 5.7 跑壘片段（`baserunning`）分類與三季合輯增量打包架構（`7c21af4`）
依 [IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md](IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md) 完成第四種片段分類全端實作，並額外建立三季跑壘合輯增量打包管線解決外部原片禁止內嵌（YouTube Error 101/150）問題：

```mermaid
flowchart LR
    subgraph Sources["資料源"]
        PBP["match_events\n(獨立跑壘 + 同半局上壘消歧)"]
        ANCH["data/gemini_manifests/\nnon_pa_event_anchors (279 筆)"]
        RAW["本機原片目錄 /\nyt-dlp --download-sections\n(遇反 Bot 止損標 needs_cookies)"]
    end

    subgraph Tab5Flow["Tab 5：球員影片集合全量收錄"]
        TM_BR["clips_manifest.py\n(錨點 PRE_ROLL=5s + 空窗內插)"]
        DB_BR["player_video_clips\n(CHECK 含 baserunning)"]
        CJ_BR["player-clips.json\n(baserunning_clips / total_baserunning)"]
    end

    subgraph CompFlow["三季跑壘合輯增量打包 (解決 101/150)"]
        BRC["scripts/build_baserunning_compilations.py\n(720p30 ±2s 緩衝 / -c copy 漂移 <1s\n支援 --incremental 增量卷冊)"]
        COMP_JSON["config/baserunning_compilations.json\n(2024: _c96ROFsYBc 21球\n2025: e0C4LvxGjFg 122球\n2026: xMDWhhHdGBA 136球)"]
    end

    subgraph Tab3Flow["Tab 3：跨源連播與 MP4 合成"]
        IDX_BR["build_highlights_index.py\n(僅收錄精準錨點 279 筆\nper-clip yt 覆寫 / 局數排序)"]
        PLAY["highlights-store.ts & youtube-player.ts\nclip.yt ?? game.yt_id\n(遇 101/150 切至 EMBED_BLOCKED 提示)"]
        REEL["build_player_reel.py\n(--raw-videos-dir 原片裁切\n無原片優雅記入 SkippedClip)"]
    end

    PBP --> TM_BR --> DB_BR --> CJ_BR
    ANCH --> TM_BR
    PBP --> IDX_BR
    ANCH --> IDX_BR
    RAW --> BRC --> COMP_JSON --> IDX_BR
    IDX_BR --> PLAY
    IDX_BR --> REEL
```

- **同隊同名跑者防呆與收錄邊界**：僅收錄獨立跑壘事件（排除打席連帶回本壘得分與 `coach_pitch_888`），於進攻半局維護前序打席上壘 `player_uid` 映射精準消歧。**Tab 5（`player-clips`）** 全數列出（含錨點與物理空窗內插）；**Tab 3（`player-reel`）** 僅收錄具備 `non_pa_event_anchors` 精準起訖秒數之片段（279 筆）。
- **跑壘合輯母片與增量卷冊模式**：`scripts/build_baserunning_compilations.py` 以 720p30 標準化並保留前後 `±2s` 緩衝供微調，`unlisted` 上傳至品牌頻道後寫入純公開註冊表 `config/baserunning_compilations.json`（已收錄 2024–2026 共 279 球）。後續新比賽可執行 `--incremental` 只打包新跑壘球數成新卷冊，不重傳既有母片。
- **跨影片來源無縫播放與禁嵌記憶**：`highlights_index.json` 以選填欄位 `yt?: string` 覆寫單筆跑壘切片來源（優先指向合輯母片，既有 PA 切片零額外位元組開銷）；前端 `youtube-player.ts` 內建 `isEmbedBlockedError()` 與 `embedBlockedVideoIds` 記憶，遇 Error 101/150 時進入 `EMBED_BLOCKED` 狀態顯示友善提示與外開 YouTube 秒數連結。

---

## 六、子系統五：雲端自動化排程與本機開發更新

專案已擴展為 **5 支 GitHub Actions 工作流程**與 **4 支 Google Colab Notebooks**，搭配雙 GAS 觸發器與本機 Vite 開發外掛，最終統一收斂至 `main` 分支部署 GitHub Pages（`download-unplayed-matches.yml` 對 Git 與 Releases 皆唯讀，僅寫入 Google Drive 與告警 Issue）。

```mermaid
flowchart LR
    subgraph Triggers["自動化與隨選執行通道"]
        GAS1["GAS: trigger_update_data.gs"] --> W1["update-data.yml\n(每日 09:41 + 入列新賽)"]
        GAS2["GAS: trigger_sync_highlights.gs"] --> W2["sync-highlights.yml\n(每 3 小時排程 + merge_only\n+ 離線索引與隱私稽核)"]
        DEVUI["本機 DEV 剪輯車\n(複製 recipe_json)"] --> W4["build-player-reel.yml\n(雲端剪輯 + YT 上傳 + 登記)"]
        SCHED_DL["每日 10:15 / 23:30\n(或手動觸發)"] --> W5["download-unplayed-matches.yml\n(純 cookies + PO Token\n唯讀 Git → 上傳 Drive)"]
        DEVUI --> COLAB_REEL["Colab GPU/CPU\ncolab_player_reel_publish.ipynb"]
        COLAB_GPU["Colab GPU\ncolab_pipeline_runner.ipynb /\ncolab_clips_auto_sync.ipynb"]
        COLAB_CPU["Colab 免費 CPU\ncolab_highlights_merge.ipynb"]
        LOCAL["本機 Vite 開發外掛\nvite-plugin-local-clips.ts"]
    end

    W5 --> GDV_DL["Google Drive\npirates_baseball/videos"]
    W5 -.->|"認證/360p 降級告警"| ISS["GitHub Issue\n(yt-cookies-alert)"]

    COLAB_GPU --> CCU["scripts/cloud_clips_update.py"]
    COLAB_CPU -.->|"選配 GITHUB_PAT"| W2

    W1 -->|"commit [skip ci]"| MAIN["GitHub main 分支"]
    W2 -->|"commit [skip ci]"| MAIN
    W4 -->|"commit [skip ci]"| MAIN
    COLAB_REEL -->|"AUTO_GIT_PUSH"| MAIN
    CCU -->|"觸發部署"| MAIN
    LOCAL -->|"精準白名單 push"| MAIN

    W1 -->|"workflow_call"| DW["deploy-web.yml"]
    W2 -->|"workflow_call"| DW
    W4 -->|"workflow_call"| DW
    MAIN -->|"web/** 異動 push"| DW
    DW --> PAGES["GitHub Pages 線上看板"]
```

- **Concurrency 互斥群組**：`update-data.yml`、`sync-highlights.yml` 與 `build-player-reel.yml` 共用 `data-pipeline`（`cancel-in-progress: false`），杜絕併發覆寫 GitHub Releases `data-latest` 狀態快照、`data/pipeline_state.json` 或 `web/public/data/highlights_*.json`；`download-unplayed-matches.yml` 對 Git 與 Releases 皆唯讀，故採獨立群組 `unplayed-video-downloader`（`cancel-in-progress: false`），不阻塞主資料管線；`deploy-web.yml` 使用 `pages`。
- **ADR-01 狀態快照分層卸載**：高頻異動之二進位 `data/pirates.db` 與 `data/segment_durations_manifest.json` 已移出 Git 追蹤，改存於 GitHub Releases Rolling Tag `data-latest`（Copy-on-Write 不可變檔名，保留近 5 版）＋ 自動月度冷備份 `data-backup-YYYY-MM`；Git `main` 僅追蹤輕量指標 `data/pipeline_state.json`，由純標準庫 `scripts/state_store.py` 統一管理拉取、推送、去重、驟降保護與樂觀併發控制。
- **分片檔存在性與空提交防護（`2ea0000`）**：`sync-highlights.yml` 與 `build-player-reel.yml` 皆會檢查選配分片檔（`highlights_meta.json`、`highlights_[0-9]{4}.json`）是否真實存在及已追蹤刪除清單，並以 `git diff --cached --quiet` 防止空提交。
- **避免 CI 迴圈部署**：GitHub Actions 自動提交訊息附加 `[skip ci]`，改由 `workflow_call` 顯式呼叫 `deploy-web.yml`。
- **本機開發隔離**：`vite-plugin-local-clips.ts` 僅 `apply: "serve"` 且限 `127.0.0.1` / `::1`。

### 6.1 Meta Muse Secure VM 每日未開賽比賽影片自動下載管線（`muse-unplayed-downloader/`）

專案將部署於 Meta Muse Secure VM 的獨立比賽影片自動下載套件納入版控（已去敏，執行排程定義見 `muse-unplayed-downloader/pirates-unplayed-downloader-daily_cron_2330.md`），每天自動將剛打完但官網可能尚未填比分的比賽原片備份至 Google Drive：

```mermaid
flowchart LR
    CRON["每日 23:30 台北時間\nMuse Cron\n(對齊 NAS 23:00-02:00)"] --> SYNC["ADR-01 指標連動\n讀 pipeline_state.json\n拉 Releases data-latest\n校驗 gzip + raw SHA-256"]
    SYNC --> SRC["三來源影片探測\n1. DB 3 小時前未開賽場次\n2. 即時 YouTube 探測 (live_yt_cache.json)\n3. 近 2 天頻道新片掃描 + 14 天 pending"]
    SRC --> ROUTE{"雙路線容錯下載\n(共用 work/staging/ 續傳\n+ 360p 降級守門)"}
    ROUTE -->|"主路線 (免 cookies)"| HP["work/home_chain_proxy.py\n(127.0.0.1:18899 → tunnel:3130\n→ Tailscale → NAS proxy.py:8899)"]
    ROUTE -->|"重試用盡 / 02:00 NAS 關機"| FB["直連 + cookies 備援"]
    HP --> VER["ffprobe 雙軌驗收\n+ 同場多影片依 sort_order\nffmpeg 合併 (merged_from)"]
    FB --> VER
    VER --> DRV["hatch_gws_cli 同步\nGoogle Drive pirates_baseball/videos\n(僅上傳完整/合併檔 + manifest + csv)"]
```

1. **排程對齊家裡 NAS 電源窗**：排程每日 23:30（台北時間）啟動，對齊家裡 Synology DS224+ 每日 23:00 開機、02:00 關機的 3 小時窗口。
2. **ADR-01 指標連動**：讀取 `main` 分支 `data/pipeline_state.json`，自 GitHub Releases `data-latest` 下載壓縮 SQLite 並校驗 gzip 與解壓後 SHA-256、檔頭與必要資料表後原子寫入。
3. **三來源影片探測**：同時整合「DB 3 小時前未開賽且已配對場次」、「未配對場次的即時 YouTube 官方頻道探測（快取於 `work/live_yt_cache.json`）」以及「近 2 天官方頻道新片掃描＋滑出窗口後最多保留 14 天的 `channel_scan_pending.json`」，避免官網／DB 同步延遲漏抓。
4. **雙路線容錯下載與續傳守門**：主路線透過 `work/home_chain_proxy.py`（`127.0.0.1:18899`）→ Muse tunnel proxy（`3130`）→ Tailscale → 家裡 NAS `proxy.py`（`8899`，免 cookies，環境變數 `MUSE_NAS_PROXY_HOST`／`MUSE_NAS_PROXY_PORT` 設定）；重試用盡或逾 02:00 NAS 關機後自動降級為直連＋cookies 備援，兩路線共用可續傳暫存 `work/staging/<video_id>/` 並受 360p 格式降級守門與 `ffprobe` 雙軌驗收保護。
5. **同場多連結合併與 Drive 同步**：同一場比賽綁定多個 YouTube 連結時，依 `sort_order` 下載並以 `ffmpeg` 合併為單檔（`manifest` 記錄 `merged_from`）；透過 `hatch_gws_cli` 僅上傳完整／合併檔與 `download_manifest.json`、`unplayed_matches_report.csv` 至 Google Drive `pirates_baseball/videos`，分段不重複上傳。
6. **隨附獨立實驗剪輯工具**：目錄內另附 `clip_inside_park_hr.py`（主播逐字稿關鍵字＋播報鏈回溯式場內全壘打剪輯）與 `make_highlights.py`（記分板 OCR 狀態機＋逐字稿＋本壘區動作爆發段錨定之「每打席最後一個 play」精華剪輯）。

### 6.2 GitHub Actions 純 `cookies.txt`＋PO Token 未開賽影片下載管線（替代 Muse VM 方案）

依 [IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md](IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md)（M1–M3 已完成實作並通過雲端實跑驗收 Run `#52548112657`，進入 M4 觀察期），為避免與既有 `muse-unplayed-downloader/` 混淆，整套雲端方案獨立建置於主專案 `scripts/` 與 `.github/workflows/`，無須 Tailscale 或連回家裡 NAS 代理：

```mermaid
flowchart LR
    TRIG["每日 10:15 / 23:30 台北時間\n或手動 workflow_dispatch\n(獨立 unplayed-video-downloader 群組)"] --> ENV["環境初始化\nPython 3.12 + Node.js 22 + ffmpeg\nrequirements-crawler + highlights\nyt-dlp[default] + bgutil 插件"]
    ENV --> DB["ADR-01 拉取資料庫\nstate_store.py pull --assets db\n(Releases data-latest)"]
    DB --> POT["啟動 Docker bgutil-provider\n(127.0.0.1:4416 /ping)\n+ umask 077 解碼 YT_COOKIES_BASE64"]
    POT --> PRE["sync_unplayed_videos_to_drive.py\n前置盤點 Drive 既有 .mp4\n拉回 manifest 與 _state/ 快取"]
    PRE --> DL["unplayed_match_downloader.py\n遠端防重 + 三來源探測\n高畫質探測 ([diag] 與降級守門)\nffprobe 驗收 + concat_copy 合併"]
    DL --> UP["16 MB Resumable Upload\n上傳新片/覆蓋異動合併檔 (略過分段)\n即刪本機 .mp4 + 回存報告與 _state/"]
    UP --> CLEAN["if: always() 條件式維護\n單一 yt-cookies-alert Issue\n+ bgutil-provider 尾段日誌\n並清理暫存與容器"]
```

- **三檔分離架構**：
  - `scripts/unplayed_match_downloader.py`：獨立雲端下載核心，保留 DB 未開賽場次／即時探測／近 2 天頻道新片掃描、360p 降級守門、`ffprobe` 雙軌驗收與同場多影片依 `sort_order` 自動合併；新增 `--existing-video-ids-file` 遠端防重、`--pot-server-url` 透傳、`--max-new-downloads`（不截斷進行中合併組）、`--min-free-gb` 磁碟止損、`_extract_ytdlp_error_tail()`（優先取 `stderr` `ERROR:` 行避開 `stdout` 尾行 `null`）、擴充 `_is_format_degraded_error()`（涵蓋 `360p 合併格式`、`Requested format is not available`、`Only images are available`）、格式探測失敗／降級 `[diag]` 診斷日誌，以及告警分類摘要欄位（`auth_or_bot_failures`、`format_degraded_failures`）。
  - `scripts/sync_unplayed_videos_to_drive.py`：複用 `src/highlights_sync.py` 之 OAuth 憑證與 Drive API v3（16 MB Resumable Upload），前置盤點 `GDRIVE_VIDEOS_FOLDER_ID` 並拉回 `download_manifest.json` 與 `_state/` 快取檔；僅上傳 `status == "downloaded"` 完整／合併檔（帶 `merged_from` 且大小不同時自動覆蓋舊單段檔），嚴格略過分段並於上傳後立即刪除本機 `.mp4` 釋放 Runner 磁碟；並以 `_FORMAT_DEGRADED_KEYWORDS` 同步偵測 `360p 合併格式`、`Requested format is not available` 與 `Only images are available`。
  - `.github/workflows/download-unplayed-matches.yml`：每日台灣時間 `10:15`（UTC `02:15`）與 `23:30`（UTC `15:30`）排程執行，採最小權限（`contents: read`、`issues: write`）、**Node.js 22**、`requirements-crawler.txt`＋`requirements-highlights.txt`＋**`yt-dlp[default]`**、啟動 Docker `brainicism/bgutil-ytdlp-pot-provider:latest`（`127.0.0.1:4416`）抵抗機房 IP 360p 降級、`umask 077` 安全解碼 `YT_COOKIES_BASE64`；告警步驟採 `if: always()`（移除不支援 `runner.temp` 的 `hashFiles` 並自動建立 `yt-cookies-alert` 標籤）提醒更換 Cookie，收尾步驟於 `if: always()` 輸出 `docker logs --tail 40 bgutil-provider` 尾段日誌並強制清理暫存與容器。

---

## 七、子系統六：MWG 1.0 六頁籤靜態前端戰情看板架構（`web/`）

前端採用 **Vite ＋ Vanilla TypeScript ＋ Modern Web Guidance (MWG 1.0)**，嚴禁引入重型前端框架，純唯讀載入靜態 JSON（零外部寫入），`vite.config.ts` 設定 `base: "./"` 相容 GitHub Pages 子路徑部署。

```mermaid
flowchart LR
    subgraph StaticData["靜態唯讀資料"]
        PJ["public/data/pirates.json"]
        CJ["public/data/player-clips.json"]
        HJ["public/data/highlights_index.json (+ 分片)"]
    end

    subgraph Entry["應用入口"]
        MAIN["main.ts\n三資料載入(索引非同步優雅降級)\n路由、主題與 DEV 本地更新窗"]
    end

    subgraph Core["core/ 狀態與純函式引擎"]
        STORE["store.ts\n全域狀態 <-> URL Query 雙向同步"]
        HSTORE["highlights-store.ts\n雙索引載入 + 挑片車 + serializeCompactRecipe"]
        FILT["filters.ts\n索引、篩選、內戰視角、聚合"]
        STATS["stats.ts\nAVG/OBP/SLG/OPS/ERA/WHIP/K7"]
        CSV["csv.ts\nUTF-8 BOM CSV 下載"]
        ANA["analytics.ts\nGA4 頁籤切換 page_view"]
        CPY["clipboard-copy.ts\n共用 MWG copy-button 委派"]
    end

    subgraph Analytics["外部流量分析（僅主看板 index.html）"]
        GA4["Google Analytics 4\n(gtag.js / G-4XB8KK4G0M)"]
    end

    subgraph UI["components/ 共用 MWG 元件"]
        HDR["header.ts (主題切換 + 挑片車計數 + DEV 捷徑)"]
        FB["filter-bar.ts (桌面列 / 手機原生 dialog)"]
        TABS["tabs.ts (WAI-ARIA 六大頁籤鍵盤操作)"]
        TBL["data-table.ts (排序 + 凍結欄 + 拖曳欄序)"]
        CB["player-combobox.ts (IME 安全搜尋)"]
        CHT["charts.ts (Chart.js 樹搖折線圖)"]
        DRW["highlight-drawer.ts (原生 dialog 抽屜 + 佇列微調)"]
        YTP["youtube-player.ts (IFrame FSM + 邊看邊調列)"]
        CART["reel-cart.ts (挑片車 + clip_trims + DEV 雲端面板)"]
        LCU["local-clips-updater.ts (僅 DEV)"]
    end

    subgraph Views["views/ 六大戰情視圖"]
        V1["opponents.ts (Tab 1：賽程戰果與對手分析)"]
        V2["player-clips.ts (Tab 2：球員影片集合)"]
        V3["player-reel.ts (Tab 3：精華影音剪輯)"]
        V4["player-profile.ts (Tab 4：球員跨屆成長檔案)"]
        V5["leaderboards.ts (Tab 5：投打排行榜)"]
        V6["overview.ts (Tab 6：分隊戰情總覽)"]
    end

    PJ --> MAIN
    CJ --> MAIN
    HJ -.->|"非同步載入不阻塞首屏"| HSTORE
    MAIN --> STORE
    MAIN --> HSTORE
    MAIN -->|"tab 變更時補送"| ANA
    ANA -.->|"gtag('event','page_view')"| GA4
    STORE --> FILT
    STATS --> FILT
    FILT --> Views
    CSV --> Views
    HSTORE --> V1
    HSTORE --> V2
    HSTORE --> V3
    HSTORE --> V4
    YTP --> DRW
    CART --> DRW
    DRW --> Views
    CPY --> DRW
    CPY --> CART
    UI --> Views
    LCU -.->|"僅 import.meta.env.DEV"| MAIN
```

### GA4 流量與 SPA 頁籤切換追蹤架構
本專案僅於主看板 [index.html](web/index.html) 整合 **Google Analytics 4（`G-4XB8KK4G0M`）**，未套用至 `web/public/gameday/*.html` 獨立複盤網頁：

```mermaid
sequenceDiagram
    actor User as 使用者
    participant HTML as web/index.html
    participant Main as main.ts / AppStore
    participant Ana as core/analytics.ts
    participant GA4 as Google Analytics 4

    User->>HTML: 首次載入主看板（含 ?tab=... 參數）
    HTML-->>GA4: async fetchpriority="low" 載入 gtag.js<br/>執行 gtag('config', 'G-4XB8KK4G0M')（自動送出首次 page_view）
    Main->>Main: lastTrackedTab = initialState.tab（避免重複計數）

    User->>Main: 切換頁籤（點擊／鍵盤／popstate／跳轉按鈕）
    Main->>Main: history.replaceState 更新網址參數
    Main->>Ana: state.tab !== lastTrackedTab → trackTabPageView(tab)
    Ana-->>GA4: gtag('event', 'page_view', { send_to, page_title, page_location, page_path })
```

- **非阻塞載入（MWG `optimize-script-priority`）**：`web/index.html` 的 `gtag.js` 標籤採 `async` 搭配 `fetchpriority="low"`，避免分析腳本與核心 JS/CSS 或 `pirates.json` 搶佔首屏頻寬；不支援 `fetchpriority` 的瀏覽器會安全忽略該屬性。
- **修正標準寫法**：統一使用官方 GA4 端點 `https://www.googletagmanager.com/gtag/js?id=G-4XB8KK4G0M`（而非 GTM 的 `gtm.js`），並呼叫 `gtag('config', 'G-4XB8KK4G0M')` 啟用資料回傳。
- **防止重複計數與安全降級**：由於 `AppStore` 採 `history.replaceState` 切換頁籤，不會觸發瀏覽器重新載入；`main.ts` 於初始掛載時以 `lastTrackedTab = initialState.tab` 避免重複送出首屏 `page_view`，僅在 `state.tab` 實際變更後由 `analytics.ts` 補送含 `?tab=...` 路徑與對應分頁標題之事件。若 `window.gtag` 不存在（如單元測試或遭廣告封鎖器擋下），`trackTabPageView()` 會安全略過回傳 `false`。

### 前端工程規範與六頁籤配置
- **頁籤順序（`web/src/components/tabs.ts` `MAIN_TABS`）**：① 賽程戰果與對手分析（`opponents`）→ ② 球員影片集合（`clips`，5 格 KPI、支援「僅跑壘」篩選、「跑壘影片連結」欄與 CSV 匯出）→ ③ **精華影音剪輯（`reel`，獨立分頁；5 格 KPI、含 `🏃 跑壘` 6 子篩選、打擊「全壘打」子篩選與「新到舊／舊到新」排序）** → ④ 球員跨屆成長檔案（`player`）→ ⑤ 投打排行榜（`leaderboards`）→ ⑥ 分隊戰情總覽（`overview`）。預設選中球員為 `黃〇越_2016-11`；播放器遇到 YouTube Error 101/150 會切入 `EMBED_BLOCKED` 友善提示並記憶禁嵌影片 ID。
- **本機 DEV 與公開模式分離**：`reel-cart.ts` 透過 `enableCloudPublish: import.meta.env.DEV` 控管——本機 DEV 模式顯示「雲端剪輯上傳 YT」面板（含 `CLOUD_REEL_WORKFLOW_URL`、`COLAB_REEL_NOTEBOOK_URL`）與本機 CLI 指令預覽；正式部署至 GitHub Pages 時自動隱藏上述開發者區塊，改顯示隊友 3 步驟送件卡（複製精華配方摘要＋下載 JSON 配方檔），並於兩種模式皆提供 `#share_reel=` 連播分享連結。
- **Baseline Widely available、IME 安全與 URL 同步**：亮暗模式以 Design Tokens 切換；行動端使用原生 `<dialog>` 附 Safari fallback；中文搜尋處理 `composition*` / `isComposing`；URL Query 雙向同步頁籤、篩選、`uid` 與 ERA 局數制。

---

## 八、SQLite 資料庫 Schema（16 資料表 ＋ 2 Views）與驗證閘道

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

### 強制驗證閘道（Verification Gates）

| 變更範圍 | 必跑驗證指令 | 驗證目標 |
| :--- | :--- | :--- |
| Python 解析／入庫／匯出 | `.venv\Scripts\python.exe src/verify.py` | 驗證外鍵、同名隔離、出局數換算、0 局責失保留、海盜內戰視角與排除教練拋打 |
| Python 靜態 JSON 匯出 | `.venv\Scripts\python.exe src/export_json.py` | 重新產出 `web/public/data/pirates.json` 並內建 SQLite Views 基準值 |
| Player Reel、跑壘合輯、雲端發布與隱私閘道 | `.venv\Scripts\python.exe scripts/check_privacy_hygiene.py` 及 `pytest tests/test_roster_and_catalog.py tests/test_player_reel_e2e.py tests/test_baserunning_compilations.py tests/test_chapters_validator.py tests/test_phase3_scale.py tests/test_player_reel_publish.py` | 驗證隱私黑名單、反向真名掃描、雙索引位元一致、跑壘合輯增量卷冊與反 Bot 止損、播放清單建立、真名淨化登記、雙通道回退與 Phase 3 分片 |
| 精華自動化、合併與改期去重 | `.venv\Scripts\python.exe -m pytest tests/test_highlights_merge.py tests/test_highlights_sync.py tests/test_highlights_match.py tests/test_batch_queue_enqueue.py tests/test_phase3_automation.py tests/test_parse_matches.py` | 驗證三層排序、碎段防誤傳、雙分頁聯集去重、workflow/GAS 契約與官網改期原地更新 |
| 影片多軌與 Track M 管線 | `.venv\Scripts\python.exe -m pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_clips_manifest.py` | 離線單元測試與防呆契約驗證 |
| GitHub Actions 未開賽影片下載與 Drive 同步 | `.venv\Scripts\python.exe -m pytest tests/test_sync_unplayed_videos_to_drive.py` | 驗證遠端 Drive 防重、PO Token 透傳、`yt-dlp` `stderr` 錯誤擷取、格式降級分類告警、合併組覆蓋與分段略過規則及 Workflow YAML 契約 |
| Colab Notebook JSON 語法 | `.venv\Scripts\python.exe -m json.tool notebooks/colab_highlights_merge.ipynb > $null` 與 `colab_player_reel_publish.ipynb` | 確保 Notebook v4 JSON 結構合法 |
| 前端 `web/` 程式（含 `highlights.test.ts`、`analytics.test.ts`） | `cd web && npm run typecheck && npm test && npm run build` | TypeScript 零錯誤、Vitest（含 GA4 頁籤追蹤、IFrame FSM、挑片車、雲端發布面板與 SQLite Views 對齊）全過、Vite 正式打包通過 |
| 前端 MWG 合規檢查 | `npx modern-web-guidance@latest legacy-scan ./web/src` | 確保無過時或不合規之 Web 寫法 |
