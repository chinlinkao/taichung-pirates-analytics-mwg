# 台中小海盜棒球數據庫 — 系統架構與資料流程總覽 (ARCHITECTURE.md)

> **建立日期**：2026-12-22  
> **專案根目錄**：`c:\Users\chinl\OneDrive\文件\就是棒MWG`  
> **配套文件**：完整檔案清單與行數統計請參閱 [PROJECT_FILES.md](PROJECT_FILES.md)；開發規範與強制驗證閘道請參閱 [AGENTS.md](AGENTS.md)。

本文件以系統架構與端到端資料流視角，完整記錄「台中小海盜棒球數據庫」的五大子系統、演算法決策分流、雲端自動化與 Serverless GPU 排程、MWG 1.0 靜態前端分層，以及 SQLite 資料庫 Schema（16 資料表 ＋ 2 生涯統計 Views）。

---

## 一、系統高層總覽（End-to-End Architecture）

專案針對「台中就是棒社區棒球聯賽 (2024–2026)」台中小海盜隊（U8 / U10 / U12 / U15）建構全自動化、零後端伺服器維運成本之數據與影片分析平台，由五大子系統協同運作：

| 子系統 | 主要入口／模組 | 執行環境 | 核心產出物 | 觸發方式 |
| :--- | :--- | :--- | :--- | :--- |
| **1. 核心賽事數據與賽程影片配對** | `run_pipeline.py`、`src/{discovery,fetch,parse,youtube_sync,youtube_match,verify,export_json}.py` | GitHub Actions / 本機 `.venv` | `data/pirates.db`、`data/youtube_videos.json`、`web/public/data/pirates.json` | 每日 09:41 排程 / GAS / 手動 / `update_all.bat` |
| **2. 賽事精華自動上傳與 Manifest 同步** | `src/highlights_sync.py`、`src/highlights_match.py` | GitHub Actions / 本機 `.venv` | `data/highlight_videos.json`、`data/gemini_manifests/`、`match_highlights` 表 | `sync-highlights.yml` 手動 / `update-data.yml` 條件式同步 / 本機 CLI |
| **3. 球員影片片段多軌定位與 GameDay** | `src/match_events.py`、`src/clips_{manifest,scorebug,asr,vlm_fallback,pipeline}.py`、`src/{audit_match_clips,export_pbp_review,export_clips_json}.py` | Track M：輕量 CI；Track A/B/C：GPU / 本機 | `player_video_clips`、`data/review_pages/`、`web/public/gameday/*.html`、`web/public/data/player-clips.json` | CI Track M（預設 `only`） / Modal L4 GPU / Colab / 本機 Vite 外掛 |
| **4. 雲端排程、Serverless GPU 與本機編排** | `.github/workflows/*.yml`、`scripts/{modal_clips_scheduler,cloud_clips_update,gas/trigger_update_data.gs}`、`notebooks/*.ipynb`、`web/vite-plugin-local-clips.ts` | GitHub Actions / Modal / Colab / GAS / 本機 DEV | 推送 `main` 分支、備份快取至 Google Drive、觸發 Pages 部署 | 排程 / `workflow_dispatch` / 本機瀏覽器視窗 |
| **5. MWG 1.0 靜態前端戰情看板** | `web/src/{main,types,core,components,views,styles}` | 使用者瀏覽器（GitHub Pages 純靜態託管） | 五大戰情頁籤、URL Query 分享連結、CSV 匯出 | 每次 `main` 分支推送前端或數據異動自動建置部署 |

```mermaid
flowchart TB
    subgraph Sources["外部資料來源"]
        MS["myscore.games (賽程/攻守/文字紀錄)"]
        YT["YouTube 兩頻道 (比賽直播/影片)"]
        GD_HL["Google Drive (精華影片與 pa_clips_manifest.json)"]
        GD_MUSE["Google Drive (Meta Muse 未開賽影片池)"]
    end

    subgraph Pipelines["數據與影片處理層"]
        P1["子系統一：數據爬蟲與影片配對 (run_pipeline.py)"]
        P2["子系統二：精華自動上傳與去敏同步 (highlights_sync.py)"]
        P3["子系統三：多軌影片定位與 GameDay (clips_pipeline.py)"]
        P4["子系統四：排程與 GPU 編排 (Actions / Modal / Colab / Vite)"]
    end

    subgraph Storage["版控儲存與靜態產出層"]
        DB["data/pirates.db (16 資料表 + 2 Views)"]
        JSON1["web/public/data/pirates.json"]
        JSON2["web/public/data/player-clips.json"]
        GD_HTML["web/public/gameday/*.html (190 場)"]
        AUDIT["data/review_pages/ (審核 JSON/CSV)"]
        MAN["data/gemini_manifests/ (去敏 Manifest)"]
    end

    subgraph Frontend["前端呈現與部署層"]
        PAGES["GitHub Pages (MWG 1.0 靜態網站)"]
        UI["五大戰情頁籤 + 單場 GameDay 複盤頁"]
    end

    MS --> P1
    YT --> P1
    MS --> P3
    GD_HL --> P2
    P2 --> YT
    P2 --> MAN
    GD_MUSE --> P4
    MAN --> P3
    P4 --> P1
    P4 --> P3

    P1 --> DB
    P2 --> DB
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
    CACHE --> S2["階段 2：parse.py\n離線解析、player_uid 歸戶\n與整數出局數 outs"]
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
7. **YouTube 抗 Bot 多層備援**：`youtube_sync.py` 依序嘗試 Watch Page HTML、Next API、Channel RSS、Data API 與 `yt-dlp`，並支援 `data/youtube_manual_overrides.csv` 人工覆寫與補傳完整版自動替換。

---

## 三、子系統二：賽事精華自動上傳與去敏 Manifest 同步

由 `src/highlights_sync.py` 與 `src/highlights_match.py` 負責，將剪輯完成的賽事精華影片與 Gemini 逐打席時間軸檔（`pa_clips_manifest.json`）自動納入平台，且與原始完整比賽影片表（`match_videos`）及球員片段表（`player_video_clips`）完全隔離。

```mermaid
flowchart LR
    subgraph Sources["來源雙模式"]
        DRV["Google Drive API v3\npirates_baseball/highlights"]
        LOC["本機掛載目錄\n(--local-dir)"]
    end

    DRV --> FILTER["自動過濾\n略過 uploaded/、mp4_segments/、\n.json/.jpg/.gdoc 非影片檔"]
    LOC --> FILTER

    FILTER -->|"精華影片 (.mp4/.mov 等)"| META["預查 pirates.db\n組裝 YouTube 標題與說明"]
    META --> UP["16 MB 分塊下載 +\nYouTube Resumable Upload\n(預設 --max-uploads 5)"]
    UP -->|"遇 403 quotaExceeded"| ABORT["安全中止並保留已完成進度"]
    UP -->|"每完成 1 支"| ATOM["原子寫入 data/highlight_videos.json\n並移至 uploaded/ 資料夾"]
    ATOM --> MATCH["highlights_match.py 三層離線配對\n1. 精準鍵 (video_id/id9685/match157)\n2. 同日結構化檔名\n3. highlight_manual_overrides.csv"]
    MATCH --> DB_HL["SQLite highlight_videos\n& match_highlights + 報表 CSV"]

    FILTER -->|"pa_clips_manifest.json"| SAN["sanitize_manifest_payload()\n白名單欄位去敏"]
    SAN --> MAN_DIR["data/gemini_manifests/\n{video_id}.json + manifest_index.json"]
```

### 關鍵設計機制
- **OAuth 雙 Token 分離**：存取 Google Drive 使用個人主帳號 `GOOGLE_REFRESH_TOKEN`；上傳影片至品牌帳戶 YouTube 頻道時使用獨立 `YOUTUBE_REFRESH_TOKEN`（由 `scripts/setup_google_oauth.py --mode youtube` 取得），避開合併權限阻擋。
- **雙重防重複上傳**：每上傳成功 1 支影片立即原子寫入 `data/highlight_videos.json` 並將來源檔搬移至 `uploaded/`；亦支援 `--dry-run` 預覽、`--subfolder` 單資料夾試跑與 `--manifests-only` 僅同步去敏 Manifest。
- **白名單去敏防個資外洩**：`pa_clips_manifest.json` 在進入 Git 追蹤目錄 `data/gemini_manifests/` 前，必須通過 `src/clips_manifest.py` 的 `sanitize_manifest_payload()`，僅保留白名單結構化欄位，杜絕主播口播未遮罩真名進入儲存庫。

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

專案支援四條自動化／隨選執行通道，最終統一收斂至 `main` 分支，並由 GitHub Pages 完成靜態部署。

```mermaid
flowchart LR
    subgraph Triggers["四大執行通道"]
        GAS["Google Apps Script\ntrigger_update_data.gs"] -->|"補強排程延遲"| W1["GitHub Actions\nupdate-data.yml\n(每日 09:41)"]
        W2["GitHub Actions\nsync-highlights.yml\n(手動 dispatch)"]
        W3["GitHub Actions\ntrigger-modal-clips.yml\n(手動 dispatch)"] --> MODAL["Modal 兩階段排程\n1. CPU 守門 (每日 09:50)\n2. 按需 L4 GPU Worker"]
        COLAB["Google Colab GPU\ncolab_clips_auto_sync.ipynb"]
        LOCAL["本機 Vite 開發外掛\nvite-plugin-local-clips.ts\n(僅 127.0.0.1 DEV 模式)"]
    end

    MODAL --> CCU["scripts/cloud_clips_update.py\nWAL 收斂 + 併發衝突防護\n+ rclone copy --update 回寫"]
    COLAB --> CCU

    W1 -->|"實質異動才 commit [skip ci]"| MAIN["GitHub main 分支"]
    W2 -->|"實質異動才 commit [skip ci]"| MAIN
    CCU -->|"不加 [skip ci] 觸發部署"| MAIN
    LOCAL -->|"精準白名單 git push"| MAIN

    W1 -->|"workflow_call"| DW["deploy-web.yml"]
    W2 -->|"workflow_call"| DW
    MAIN -->|"web/** 異動 push"| DW
    DW --> PAGES["GitHub Pages 線上看板"]
```

### 併發控制與省費策略
- **Concurrency 互斥群組**：
  - `data-pipeline`（`update-data.yml` 與 `sync-highlights.yml` 共用，`cancel-in-progress: false`），避免兩支寫回 `data/pirates.db` 的流程互相覆寫。
  - `pages`（`deploy-web.yml`），確保部署順序穩定。
  - `modal-clips-trigger`（`trigger-modal-clips.yml`），防止重複啟動 GPU 任務。
- **避免 CI 迴圈部署**：GitHub Actions 自動資料提交訊息會附加 `[skip ci]`，並改由 `workflow_call` 顯式呼叫 `deploy-web.yml`；Colab／Modal 提交不加 `[skip ci]`，交由 `web/**` 路徑條件觸發部署。
- **Modal 兩階段極致省費架構**：
  1. **階段一（CPU 守門 `dispatch_daily_clips_sync`，每日台灣時間 09:50）**：僅用 `cpu=1.0` 透過 `rclone lsjson` 零流量比對 Drive Muse 影片池與快取檔名；若無新片或場次可直接走 Track M，直接結束不啟動 GPU（近乎零成本）。
  2. **階段二（按需 L4 GPU Worker `run_gpu_clips_worker` ＋ Volume `/vol`）**：僅下載必要 MP4，執行完畢後無論成功或失敗皆於 `finally` 透過 `rclone copy --update` 回寫快取至 Google Drive（嚴禁具破壞性之 `sync/delete`）。
- **本機開發外掛安全隔離**：`web/vite-plugin-local-clips.ts` 透過 `apply: "serve"` 僅在開發模式掛載，檢查迴環位址（`127.0.0.1` / `::1`）；搭配 `src/components/local-clips-updater.ts` 於 `import.meta.env.DEV` 動態載入，正式建置會完全 Tree-Shake 移除。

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
| 影片多軌／Track M／精華管線 | `.venv\Scripts\python.exe -m pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_clips_manifest.py tests/test_highlights_match.py tests/test_highlights_sync.py` | 離線單元測試與防呆契約驗證 |
| 前端 `web/` 程式 | `cd web && npm run typecheck && npm test && npm run build` | TypeScript 零錯誤、Vitest 算式與 SQLite Views 一致、Vite 正式打包通過 |
| 前端 MWG 合規檢查 | `npx modern-web-guidance@latest legacy-scan ./web/src` | 確保無過時或不合規之 Web 寫法 |
