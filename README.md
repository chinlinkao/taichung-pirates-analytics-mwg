# 🏴‍☠️ 台中小海盜棒球數據庫 (Taichung Pirates Baseball Analytics)

本專案針對「台中就是棒社區棒球聯賽 (2024–2026)」的台中小海盜隊（U8 / U10 / U12 / U15），建立端到端的賽事數據爬取、YouTube 比賽影片與精華自動上傳、球員影片片段多軌定位、GameDay 單場複盤網頁產出，以及零冷啟動的現代化靜態響應式戰情看板。

> **配套文件**  
> - 系統架構、資料流程與 SQLite ER 圖：[ARCHITECTURE.md](ARCHITECTURE.md)  
> - 完整專案程式碼與檔案清單：[PROJECT_FILES.md](PROJECT_FILES.md)  
> - 開發規範、棒球數據鐵則與驗證閘道：[AGENTS.md](AGENTS.md)  
> - Google OAuth 雙 Token 與精華自動上傳設定手冊：[docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md](docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md)  
> - 新賽事自動入列 Google Sheet 與 Gemini 精華自動化設定指南：[docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md](docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md)  
> - 已上傳 YouTube 精華賽事重切與覆蓋 SOP：[docs/HIGHLIGHTS_RECLIP_SOP.md](docs/HIGHLIGHTS_RECLIP_SOP.md)  
> - Player Reel（Phase 5 / Phase 3）跨場個人精華與章節同步實作計畫：[IMPLEMENTATION_PLAN_PLAYER_REEL.md](IMPLEMENTATION_PLAN_PLAYER_REEL.md)  
> - 雲端剪輯上傳 YT 並自動登記個人精華實行計畫：[IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md](IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md)  
> - 隊友自助挑選與剪輯精華四方案計畫（方案 1、2 已實作）：[IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md](IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md)  
> - 跑壘片段（`baserunning`）分類與三季合輯打包計畫：[IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md](IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md)
> - GitHub Actions 純 `cookies.txt`＋PO Token 未開賽影片下載實作方案：[IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md](IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md)

---

## 🌟 功能特點

1. **禮貌爬蟲與本地快取 (`src/fetch.py`)**：
   - 安全合規爬取 `myscore.games` 賽事紀錄，嚴格落實單線程循序、`>= 1.5` 秒請求間隔與本地 `data/raw_html/` 快取保護。
2. **清洗、入庫與強制驗算閘道 (`src/parse.py`, `src/db.py`, `src/verify.py`)**：
   - SQLite（16 張資料表 ＋ 2 張生涯統計 Views，強制開啟 `PRAGMA foreign_keys = ON`）。
   - 嚴格以 `player_uid` 跨屆歸戶，精準隔離同名同姓選手（例如 `蔡〇宇_2015-11` 與 `蔡〇宇_2017-06`）。
   - 投球局數一律轉換為整數出局數（`outs = round(float(ip) * 3)`），並完整保留 0 局責失紀錄；精準判定海盜內戰勝負視角並排除教練拋打（`coach_pitch_888`）。
3. **YouTube 比賽影片、新賽事自動入列、多段精華無損合併與上傳 (`src/youtube_*.py`, `src/batch_queue_enqueue.py`, `src/highlights_*.py`)**：
   - 自動同步兩頻道「海盜」比賽影片並進行多維度賽程配對（內建抗 Bot 多層備援與人工覆寫表），並於 `parse.py` 支援同 `boxscore_url` 官網改期去重原地更新。
   - 每日偵測新完賽且具實質逐打席文字紀錄（`match_events > 0`）的場次，經跨雙分頁聯集去重後自動入列線上 Google Sheet 優先分頁 **`new_games_queue`（`N001+`）**，交由跨專案 `Code.gs`、Gemini App Gmail Monitor 與納管於 `gemini_skills/` 的雙技能包（`baseball-pa-batch-dispatcher.zip` ＋ `baseball-pa-highlight-clipper-gemini-vm.zip`）優先派工剪輯（零付費 Gemini API）。
   - 透過三通道（GitHub Actions `sync-highlights.yml`、Colab 免費 CPU `colab_highlights_merge.ipynb`、本機 CLI）共用 `src/highlights_merge.py` 無損合併多段精華並自動收攏型態 B 碎段；`src/highlights_sync.py` 內建 P0 碎段防誤傳過濾，支援 OAuth 雙 Token 上傳至品牌帳戶（預設上限 `25` 支/輪）、雙分頁聯掃回寫 `Q`/`R` 欄，並增量同步白名單去敏之 `pa_clips_manifest.json` 至 `data/gemini_manifests/`。
4. **球員影片片段多軌定位與 GameDay 靜態複盤頁 (`src/clips_*.py`, `src/audit_match_clips.py`, `src/export_pbp_review.py`)**：
   - **Track M 免三軌快速通道優先**（`src/clips_manifest.py`，純標準庫、零 GPU，支援雙段原片拆分映射與局部半局對齊，191/191 已完賽場次 100% 覆蓋；並新增第四種片段分類 `baserunning` 獨立跑壘，經同半局上壘 `player_uid` 追蹤消歧）。
   - **傳統 A/B/C 三軌 GPU 備援**：軌道 A（Scorebug OCR 狀態機）→ 軌道 B（`faster-whisper` ASR 語音半局與 DP 精修）→ 軌道 C（Gemini VLM 3×3 九宮格 ＋ OpenCV ±2s 微調，受五道寫回防呆閘門與保護錨點約束）。
   - 產出全場時間軸審核報告（`data/review_pages/`）與 190 場 MWG 靜態 GameDay 逐打席複盤網頁（`web/public/gameday/`，檔名主鍵防海盜內戰覆寫）。
5. **靜態 JSON 匯出 (`src/export_json.py`, `src/export_clips_json.py`, `scripts/build_highlights_index.py`)**：
   - 從唯讀 SQLite 資料庫分別匯出 `web/public/data/pirates.json`（含預判 `pirate_side` 與 SQLite Views 基準值）、`web/public/data/player-clips.json`，以及雙層體積閘道保護之 `web/public/data/highlights_index.json`（搭配 `data/segment_durations_manifest.json` 確保 CI 離線重建 100% 位元一致）。
6. **跨場個人精華 Player Reel（Phase 5 / Phase 3）、雲端發布 YT 雙通道與 YouTube 章節同步 (`tools/player_reel/`, `scripts/{build_player_reel,publish_player_reel,check_privacy_hygiene,sync_yt_chapters}.py`)**：
   - 支援不可變 `clip_id` 契約（含 `_defense_F{1..9}` 無碰撞守位與 `_EV..._baserunning` 跑壘切片）、`ReelRecipe v1.1`（`player` / `mixed` scope 及可選 `clip_trims` 秒數微調裁切與獨立快取）、Fast / Showcase 雙軌合成（`1080p30/60`、2-pass `loudnorm`、Pillow 轉播級圖卡、HDR→SDR、9:16 投打捕主審智慧構圖 `framing.py`、BGM 混音）、`--raw-videos-dir` 跑壘原片精準裁切、Phase 3 `--hwaccel` 硬體加速自動回退 `libx264`、`GDriveAPIBackend`（含型態 B 與 `uploaded/` 雙回退）、球季分片索引與 `--prune-cache` LRU 清理。
   - 新增三季跑壘精華合輯增量打包管線（`scripts/build_baserunning_compilations.py` ＋ `config/baserunning_compilations.json`），將 2024–2026 共 279 球精準跑壘錨點合併為 3 支 `unlisted` 合輯母片（支援 `--incremental` 增量卷冊），避開外部原片禁止內嵌（Error 101/150）。
   - 提供三棲發布引擎 `scripts/publish_player_reel.py` 支援 **GitHub Actions（`build-player-reel.yml`）** 與 **Google Colab（`colab_player_reel_publish.ipynb`）** 雙雲端通道：剪輯成片、上傳 YouTube（預設 `unlisted`＋自動查找／建立 `"Pirates Player Reels"` 播放清單）、經真名遮罩淨化登記至 `config/player_reels.yaml`、重建公開索引並通過隱私稽核部署網站。
   - 提供配額安全之 YouTube 逐打席章節批次同步（10 秒合併防呆、`<>` 清洗、手動時間戳防撞、`quotaExceeded` 即停），並以 `scripts/check_privacy_hygiene.py` 強制守護未成年球員隱私。
7. **MWG 1.0 現代靜態前端戰情看板 (`web/`)**：
   - 採用 **Vite + Vanilla TypeScript + Modern Web Guidance (MWG 1.0)** 實作（無重型框架），提供**六大頁籤**：賽程戰果與對手分析（含 Gameday／原片／精華連結）、**球員影片集合（5 格 KPI、含「僅跑壘」篩選與跑壘連結欄）**、**精華影音剪輯（獨立分頁，5 格 KPI、含攻守投跑雙層篩選、`🏃 跑壘` 6 子篩選、打擊「全壘打」篩選與「新到舊／舊到新」排序）**、球員跨屆成長檔案、投打排行榜、分隊戰情總覽。
   - 內建原生 `<dialog>` 跨場連播抽屜、YouTube IFrame FSM 播放器（含跨來源 `clip.yt ?? game.yt_id` 無縫連播、Error 101/150 `EMBED_BLOCKED` 友善提示與外開連結、邊看邊調 `.yt-trim-bar` 與佇列 `<details>` 秒數微調面板）、**`#share_reel=` 唯讀精華連播分享連結**、共用 MWG `copy-button` 模組（`core/clipboard-copy.ts`）、版本化 `localStorage` 挑片車與微調狀態（正式版顯示隊友 3 步驟配方送件卡；本機 DEV 模式顯示 Python CLI 預覽與「☁️ 雲端剪輯上傳 YT」內嵌面板）、亮暗主題切換、可拖曳欄序數據表、IME 安全球員搜尋選單、URL Query 分享連結、GA4 流量與 SPA 頁籤切換追蹤（`web/index.html`、`web/src/core/analytics.ts`，`G-4XB8KK4G0M`）與 DEV 本機一鍵更新視窗。

---

## 🚀 快速上手 (Quick Start)

### 1. 建立 Python 虛擬環境與執行數據管線

```powershell
# 建立並啟動虛擬環境 (Python 3.11+)
python -m venv .venv
.venv\Scripts\Activate.ps1

# 安裝核心爬蟲與管線依賴
pip install -r requirements-crawler.txt

# （選裝）賽事精華自動上傳與去敏 Manifest 同步依賴
pip install -r requirements-highlights.txt

# （選裝）球員影片 A/B/C 三軌本機 GPU/OCR/ASR 辨識依賴
pip install -r requirements-clips.txt

# 全新 clone 初次開發前，先自 GitHub Releases 拉取 SQLite 資料庫與時長側車檔
.venv\Scripts\python.exe scripts/state_store.py pull --assets db,durations

# 離線重構入庫、驗算並匯出前端靜態 JSON（不發出網路請求）
.venv\Scripts\python.exe run_pipeline.py --parse-only
# Windows 亦可直接雙擊：run_pipeline_parse_only.bat

# 免 GPU Track M 球員影片片段直建與 GameDay 網頁產出
.venv\Scripts\python.exe src/clips_pipeline.py --manifest-mode only
.venv\Scripts\python.exe src/export_pbp_review.py --all
.venv\Scripts\python.exe src/export_clips_json.py

# 離線重建 Player Reel 公開雙索引並執行隱私強制稽核
.venv\Scripts\python.exe scripts/build_highlights_index.py --offline-public-only
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py

# 依挑片車匯出之配方檔合成個人精華（或 --prune-cache 清理快取）
.venv\Scripts\python.exe scripts/build_player_reel.py --recipe reel_recipe.json --mode showcase

# 預覽／同步 YouTube 逐打席章節
.venv\Scripts\python.exe scripts/sync_yt_chapters.py --dry-run

# 日常更新當季賽事並推送 GitHub（Windows 可直接雙擊，作為本機備援）
update_all.bat

# 全面探索全新賽事組別並推送 GitHub（新賽季開打時使用）
update_full_discovery.bat
```

### 2. 啟動新版 MWG 前端看板 (`web/`)

```powershell
# Windows 可直接雙擊啟動本機開發預覽（自動開啟瀏覽器）：
run_web_dev.bat

# 或手動執行（需 Node.js 20+）：
cd web
npm install
npm run dev
```

### 3. 強制驗證閘道（開發與測試）

```powershell
# Python 核心數據驗算與靜態 JSON 匯出
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py

# Python 離線單元測試（影片多軌 / Track M / 精華合併與自動化 / Player Reel 雲端發布 / 未開賽下載 / 改期去重）
.venv\Scripts\python.exe -m pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_clips_manifest.py tests/test_highlights_match.py tests/test_highlights_merge.py tests/test_highlights_sync.py tests/test_batch_queue_enqueue.py tests/test_phase3_automation.py tests/test_parse_matches.py tests/test_roster_and_catalog.py tests/test_player_reel_e2e.py tests/test_chapters_validator.py tests/test_phase3_scale.py tests/test_player_reel_publish.py tests/test_sync_unplayed_videos_to_drive.py
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py

# 前端型別檢查、Vitest 測試、正式建置與 MWG 合規掃描
cd web
npm run typecheck
npm test
npm run build
cd ..
npx modern-web-guidance@latest legacy-scan ./web/src
```

---

## 📂 專案結構說明

完整 2026-12-29 檔案清單、行數統計與各模組職責請見 [PROJECT_FILES.md](PROJECT_FILES.md)。

```text
├── .github/workflows/                 # 5 支自動化工作流程
│   ├── update-data.yml                #   每日 09:41 同步賽果、Track M、GameDay 與新場次入列 Sheet
│   ├── sync-highlights.yml            #   每 3 小時排程＋手動精華無損合併、上傳與看板更新
│   ├── build-player-reel.yml          #   手動雲端剪輯個人精華、上傳 YT 並自動登記清單
│   ├── download-unplayed-matches.yml  #   每日 10:15/23:30 純 cookies+PO Token 下載未開賽影片至 Drive
│   └── deploy-web.yml                 #   建置 web/ 並部署 GitHub Pages
├── config/                            # Player Reel 設定、公開遮罩名冊與跑壘合輯對照表（4 檔）
├── docs/                              # 操作設定手冊、重切 SOP 與 Phase 5 盤點筆記（4 檔）
├── gemini_skills/                     # Gemini App 雲端雙技能 ZIP 封裝包（2 檔：調度器與 Stage 0–3 剪輯核心）
├── muse-unplayed-downloader/          # Meta Muse Secure VM 比賽影片每日下載器、鏈式代理與輔助剪輯工具（17 檔，已去敏）
├── notebooks/                         # Colab GPU 辨識、全雲端同步、免費 CPU 合併與個人精華發布 (4 檔)
├── scripts/                           # 雙索引、狀態快照 (state_store.py)、未開賽影片雲端下載同步引擎、個人精華/發布 CLI、隱私稽核、章節同步、GAS
│   └── gas/                           #   雙 GAS 觸發器（trigger_update_data / trigger_sync_highlights）
├── tools/player_reel/                 # Phase 5 / Phase 3 個人精華產生器、智慧構圖與登記核心套件（13 檔）
├── src/                               # Python 後端模組（24 檔）
│   ├── seed_loader.py / discovery.py / fetch.py / parse.py / db.py / verify.py / export_json.py
│   ├── youtube_sync.py / youtube_match.py
│   ├── batch_queue_enqueue.py / highlights_merge.py / highlights_sync.py / highlights_match.py
│   ├── match_events.py / clips_manifest.py / clips_scorebug.py / clips_asr.py
│   └── clips_vlm_fallback.py / clips_pipeline.py / import_gemini_manifest.py / audit_match_clips.py / export_pbp_review.py / export_clips_json.py
├── tests/                             # Python 離線單元與整合測試（32 檔）
├── data/                              # pipeline_state.json (Git 指標)、章節狀態、種子 CSV、Manifest 與審核報表（pirates.db 與時長側車卸載至 GitHub Releases）
├── web/                               # MWG 1.0 現代靜態前端（Vite + Vanilla TypeScript）
│   ├── vite.config.ts                 #   base: "./" 相容 GitHub Pages 子路徑部署
│   ├── vite-plugin-local-clips.ts     #   本機 DEV 模式專屬一鍵更新影片 API 外掛
│   ├── public/data/                   #   pirates.json、player-clips.json 與 highlights_index.json
│   ├── public/gameday/                #   191 場 MWG 靜態單場複盤 HTML
│   └── src/                           #   core / components (抽屜・FSM・挑片車) / views (6 大頁籤) / styles / tests
├── ARCHITECTURE.md                    # 系統架構、資料流與 SQLite ER 圖總覽
├── PROJECT_FILES.md                   # 完整專案程式碼及檔案清單
├── AGENTS.md                          # 專案開發規範、爬蟲紅線與數據鐵則
├── run_pipeline.py                    # 核心數據管線總入口
├── run_pipeline_parse_only.bat        # Windows 離線解析重構批次腳本
├── run_web_dev.bat                    # Windows 一鍵啟動前端開發預覽
├── update_all.bat                     # Windows 一鍵更新當季戰績並推送 main
└── update_full_discovery.bat          # Windows 全面探索全新賽事並推送 main
```

---

## ☁️ 雲端自動化更新與部署

本儲存庫整合五條雲端工作流程與多種執行通道：

1. **每日自動賽果同步與新場次入列（[.github/workflows/update-data.yml](.github/workflows/update-data.yml)）**：
   - 每天 **台灣時間 09:41（UTC 01:41）** 自動啟動（亦透過 [scripts/gas/trigger_update_data.gs](scripts/gas/trigger_update_data.gs) 補強排程延遲）：條件式增量同步去敏 Manifest → `run_pipeline.py --auto-current` → 免 GPU Track M 片段直建、`export_pbp_review.py --all` 與 `verify.py` → 條件式執行 `src/batch_queue_enqueue.py` 將新完賽文字紀錄自動入列 `new_games_queue` → **僅於有實質異動時**提交 `[skip ci]` 並透過 `workflow_call` 呼叫 `deploy-web.yml`。
   - 支援手動 **Run workflow** 指定 `refresh_year`、`refresh_season`、`discover` 或 `force`。
2. **賽事精華無損合併、上傳、雙索引與隱私稽核（[.github/workflows/sync-highlights.yml](.github/workflows/sync-highlights.yml)）**：
   - 已啟用**每 3 小時自動排程（`17 */3 * * *`）**，並搭配 [scripts/gas/trigger_sync_highlights.gs](scripts/gas/trigger_sync_highlights.gs) 雙分頁聯掃事件觸發與手動 `workflow_dispatch`（支援 `auto_merge_segments`、`merge_only`、`writeback_sheet`、`max_uploads=25`、`dry_run`、`subfolder`、`match_only`、`manifests_only`、`run_track_m_clips` 等選項），完成 Google Drive 無損合併、碎段防誤傳過濾、上傳 YouTube、回寫 Sheet `Q`/`R` 欄、三層配對、Track M、GameDay 精華膠囊同步、**離線重建 `highlights_index.json`（含球季分片支援）與 `check_privacy_hygiene.py` 強制隱私稽核**後按異動提交並部署。
3. **雲端個人精華剪輯與自動登記（[.github/workflows/build-player-reel.yml](.github/workflows/build-player-reel.yml) & `notebooks/colab_player_reel_publish.ipynb`）**：
   - 本機開發模式開啟看板時，在剪輯車點擊「☁️ 雲端剪輯上傳 YT」可複製精簡 `recipe_json`，貼至 GitHub Actions `build-player-reel.yml`（免設額外密鑰）或 Google Colab（支援 T4/L4 GPU 與 Drive 備份），自動完成剪輯、上傳 YT（預設 `unlisted`＋`"Pirates Player Reels"` 播放清單）、真名遮罩淨化登記 `config/player_reels.yaml`、隱私稽核並部署 GitHub Pages。
4. **Google Colab 雲端辨識**：
   - 可使用 `notebooks/colab_clips_auto_sync.ipynb` 於 Google Colab 執行雲端影片辨識與同步。
5. **開發模式限定本機更新入口**：
   - 本機以 `run_web_dev.bat`（或 `npm run dev`）開啟看板時，會動態載入 `local-clips-updater.ts` 與 `vite-plugin-local-clips.ts`（僅限 `127.0.0.1` / `::1`），顯示 GitHub Actions 手動更新捷徑，並於挑片車啟用「☁️ 雲端剪輯上傳 YT」面板；正式建置部署至 GitHub Pages 時會自動隱藏／Tree-Shake 移除。
6. **本機開發同步提醒**：
   - 雲端排程會自動更新 GitHub Releases `data-latest` 狀態快照（`pirates.db` 與 `segment_durations_manifest.json`）並推送最新 `data/pipeline_state.json`、`web/public/data/*.json` 與 `web/public/gameday/*.html` 回 `main`；本機修改或執行批次檔前請先執行 `git pull` 與 `.venv\Scripts\python.exe scripts/state_store.py pull --assets db,durations` 以避免衝突。
7. **GitHub Pages 線上部署（[.github/workflows/deploy-web.yml](.github/workflows/deploy-web.yml)）**：
   - **Settings → Pages → Build and deployment → Source** 選擇 **GitHub Actions**。
   - **線上網址**：https://chinlinkao.github.io/taichung-pirates-analytics-mwg/
8. **Meta Muse Secure VM 每日未開賽影片下載（`muse-unplayed-downloader/`）**：
   - 每日 **台灣時間 23:30** 排程執行（對齊家裡 NAS 23:00–02:00 開機窗）：讀取 `data/pipeline_state.json` 自 GitHub Releases `data-latest` 同步並驗證 DB → 整合三來源探測（DB 3 小時前未開賽場次、即時 YouTube 探測、近 2 天頻道新片掃描）→ 以家裡網路出口鏈式代理為主路線（失敗自動切直連＋cookies 備援，支援斷點續傳與同場多影片合併）下載最高畫質原片並同步至 Google Drive `pirates_baseball/videos`。詳見 `muse-unplayed-downloader/README.md` 與 `pirates-unplayed-downloader-daily_cron_2330.md`。
9. **GitHub Actions 純 `cookies.txt`＋PO Token 未開賽影片下載（[.github/workflows/download-unplayed-matches.yml](.github/workflows/download-unplayed-matches.yml)）**：
   - 獨立於 `muse-unplayed-downloader/`（無須 Tailscale 或家裡 NAS 代理），每日 **台灣時間 10:15 與 23:30** 排程執行（已通過雲端實跑驗收 Run `#52548112657`）：Python 3.12＋**Node.js 22**＋**`yt-dlp[default]`**＋`requirements-crawler.txt`/`requirements-highlights.txt` → 自 Releases 拉取 DB → 啟動 Docker `bgutil-ytdlp-pot-provider` 抗 360p 降級 → 安全解碼 `YT_COOKIES_BASE64` → 由 `scripts/sync_unplayed_videos_to_drive.py` 呼叫 `scripts/unplayed_match_downloader.py` 完成遠端 Drive 防重、下載、同場多連結合併與覆蓋上傳至 `GDRIVE_VIDEOS_FOLDER_ID`；若遇 Cookie 失效或格式降級（`360p 合併格式`／`Requested format is not available`／`Only images are available`）則自動以單一 `yt-cookies-alert` Issue 告警，收尾並輸出 `bgutil-provider` 尾段日誌。詳見 [IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md](IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md)。
