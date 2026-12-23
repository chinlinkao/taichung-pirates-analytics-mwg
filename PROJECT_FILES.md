# 台中小海盜棒球數據庫 — 專案程式碼及檔案清單

> **整理時間**：2026-12-23  
> **專案根目錄**：`c:\Users\chinl\OneDrive\文件\就是棒MWG`  
> **配套文件**：系統架構、五大子系統流程圖與資料庫 ER 圖請參閱 [ARCHITECTURE.md](ARCHITECTURE.md)；開發規範與強制驗證閘道請參閱 [AGENTS.md](AGENTS.md)；新賽事自動入列 Google Sheet 與精華自動化設定請參閱 [docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md](docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md)。  
> **技術架構**：Python 3.11+ 賽事數據／Google Sheet 三頁雙佇列自動入列／三通道多段精華無損合併與上傳／四模式球員影片定位管線 ＋ SQLite（16 資料表 ＋ 2 生涯統計 Views）＋ GitHub Actions / Google Apps Script / Modal Serverless GPU / Google Colab 雲端編排 ＋ Vite / Vanilla TypeScript / MWG 1.0 五頁籤戰情看板與 GameDay 靜態複盤網頁

---

## 一、專案總覽與量化統計

本專案針對「台中就是棒社區棒球聯賽 (2024–2026)」台中小海盜隊（U8 / U10 / U12 / U15）建立端到端數據與影片分析平台，核心由四大區塊構成：

1. **核心賽事數據與 YouTube 配對管線（`run_pipeline.py` ＋ `src/` 核心模組）**：自動探索並禮貌爬取 `myscore.games` 網頁、離線解析入庫 SQLite（含同 `boxscore_url` 官網改期去重防呆）、同步兩個 YouTube 頻道並完成賽程配對、執行交叉驗算閘道，匯出純靜態 `pirates.json`。
2. **新賽事自動入列 Google Sheet、三通道精華無損合併與上傳閉環（`src/batch_queue_enqueue.py`、`src/highlights_merge.py`、`src/highlights_sync.py`、`src/highlights_match.py`、`notebooks/colab_highlights_merge.ipynb`、`scripts/gas/trigger_sync_highlights.gs`）**：每日偵測新完賽且具實質逐打席文字紀錄場次，經跨雙分頁聯集去重後追加至 `new_games_queue`（`N001+`）；再透過 GitHub Actions、Colab 免費 CPU Notebook 與本機 CLI 三通道複用 `highlights_merge.py` 無損合併多段精華並收攏型態 B 碎段，搭配 P0 碎段防誤傳過濾上傳 YouTube（上限 25 支/輪）、回寫 `Q`/`R` 欄並同步去敏 `pa_clips_manifest.json`。
3. **球員影片片段多軌定位、審核、GameDay 與雲端 GPU 編排（`src/match_events.py`、`src/clips_*.py`、`src/audit_match_clips.py`、`src/export_pbp_review.py`、`scripts/`、`notebooks/`、`.github/workflows/`）**：以純標準庫 Track M（Manifest 快速通道）為優先，保留軌道 A（Scorebug OCR）、軌道 B（`faster-whisper` ASR）、軌道 C（Gemini VLM ＋ OpenCV 微調）完整 GPU 備援；產出審核報告、190 場 MWG 靜態 GameDay 複盤頁與 `player-clips.json`，並整合 GitHub Actions、Modal 兩階段省費排程與 Google Colab 自動化同步。
4. **MWG 1.0 靜態戰情看板與本機開發外掛（`web/`）**：無重型框架（Vite ＋ Vanilla TypeScript），純唯讀載入 `pirates.json` 與 `player-clips.json` 部署於 GitHub Pages；開發模式另提供僅限迴環介面的本機一鍵影片更新外掛。

### 檔案數量與規模摘要

| 分類 | 檔案數 | 行數／容量摘要 | Git 版控狀態 |
| :--- | :---: | :--- | :--- |
| 根目錄文件、計畫書、依賴與腳本 | 31 | 4,790 行（含本次更新之 `ARCHITECTURE.md`、`README.md` 與本檔；詳見第三節） | 26 已追蹤 ＋ 5 未追蹤（`.env` 及 4 份工作規格） |
| Python 後端模組（`src/`） | 24 | 25,931 行（1.01 MB） | 全數已追蹤 |
| 雲端排程、編排與輔助腳本（`scripts/`，含 `scripts/gas/`） | 14 | 9,188 行（370.7 KB） | 全數已追蹤 |
| 自動化測試（`tests/` 25 檔 ＋ `web/src/tests/` 2 檔） | 27 | 14,076 行（Python 13,139L ＋ TypeScript 937L） | 26 已追蹤 ＋ 1 未追蹤（見 3.6 節） |
| Notebooks 與操作手冊（`notebooks/` 3 檔 ＋ `docs/` 2 檔） | 5 | 1,577 行（83.9 KB） | 全數已追蹤 |
| CI/CD 工作流程（`.github/workflows/`） | 4 | 800 行（31.0 KB） | 全數已追蹤 |
| 前端組態、外掛與靜態 JSON（`web/` 根目錄 6 檔 ＋ `favicon.svg` ＋ `public/data/` 2 檔） | 9 | 組態與外掛 2,622 行（84.6 KB）；`pirates.json` 445.7 KB、`player-clips.json` 4.06 MB | 全數已追蹤（`node_modules/`、`dist/`、`.vite/` 忽略） |
| 前端原始碼（`web/src/`，不含測試） | 22 | 10,013 行（295.3 KB） | 全數已追蹤 |
| 單場靜態 GameDay 複盤頁（`web/public/gameday/`） | 190 | 15.74 MB（190 份 HTML） | 全數已追蹤 |
| 納入版控之資料檔（`data/` 頂層檔） | 11 | `pirates.db` 5.20 MB ＋ CSV / JSON 約 893 KB | 9 已追蹤 ＋ 2 未追蹤（`match_video_pbp_links.*`） |
| 去敏 Manifest 與審核報表目錄（`data/gemini_manifests/`、`data/review_pages/`） | 278 | 86 Manifest（5.01 MB）＋ 192 審核 JSON/CSV（753.1 KB） | 全數已追蹤 |
| 歷史版本備份（`backups/clips_v1_pre_voice_first/`） | 7 | 321.6 KB | 全數已追蹤 |
| 專案技能庫（`.agents/skills/`） | 216 | 2.07 MB（4 套技能） | 全數已追蹤 |
| 本地快取與實驗產物（`.gitignore` 忽略；原 `OLD/` 已移除） | 881 | 約 1,204.4 MB（含 `audios_export/` 1.00 GB） | `.gitignore` 忽略 |

> 目前 Git 儲存庫共追蹤 **830** 個檔案；另有 **7** 個工作區未追蹤檔案（不含 `.env`）與 **881** 個 `.gitignore` 忽略之本地快取／實驗檔案，以及 `.venv/` 與 `web/node_modules/`。

---

## 二、專案目錄樹結構

```text
就是棒MWG/
├── .agents/
│   └── skills/                           # [版控] 專案技能庫 (216 檔)
│       ├── modern-web-guidance/          #   MWG 1.0 開發指南 (212 檔)
│       ├── gemini-api-dev/               #   Gemini API 開發技能 (2 檔)
│       ├── gemini-api-cli/               #   Gemini CLI 技能 (1 檔)
│       └── player-clips-pipeline/        #   球員影片三軌辨識規範技能 (1 檔)
├── .github/
│   └── workflows/                        # [版控] GitHub Actions 工作流程 (4 檔)
│       ├── deploy-web.yml                #   建置 web/ 並部署 GitHub Pages
│       ├── update-data.yml               #   每日 09:41 同步賽果、Track M、GameDay 與新場次入列
│       ├── sync-highlights.yml           #   每 3 小時排程＋手動精華合併、上傳、Manifest 同步與看板更新
│       └── trigger-modal-clips.yml       #   手動觸發 Modal Serverless GPU 雲端管線
├── .venv/                                # [忽略] Python 3.11+ 本地虛擬環境
├── backups/
│   └── clips_v1_pre_voice_first/         # [版控] Voice-First 改版前快照備份 (7 檔)
│       ├── BACKUP_README.md
│       ├── PLAYER_CLIPS_IDENTIFICATION.md
│       ├── notebooks/colab_pipeline_runner.ipynb
│       └── src/clips_{asr,pipeline,scorebug,vlm_fallback}.py
├── data/
│   ├── pirates.db                        # [版控] SQLite 核心資料庫 (5.20 MB, 16 表 + 2 Views)
│   ├── 海盜隊網頁標題.csv                  # [版控] myscore.games 聯賽種子清單 (42L)
│   ├── youtube_videos.json               # [版控] YouTube 兩頻道「海盜」影片快取 (4,645L)
│   ├── youtube_match_mapping_report.csv  # [版控] YouTube 比賽與賽程配對報表 (202L)
│   ├── youtube_manual_overrides.csv      # [版控] YouTube 賽程配對人工覆寫表 (3L)
│   ├── highlight_videos.json             # [版控] 賽事精華影片註冊表 (1,266L)
│   ├── highlight_match_mapping_report.csv# [版控] 賽事精華與賽程配對報表 (91L)
│   ├── highlight_manual_overrides.csv    # [版控] 賽事精華人工覆寫表 (1L)
│   ├── player_clip_overrides.csv         # [版控] 球員影片時間戳人工／Gemini 覆寫表 (509L)
│   ├── match_video_pbp_links.csv         # [未追蹤] 本機匯出之比賽影片／文字紀錄對照表 (550L)
│   ├── match_video_pbp_links.json        # [未追蹤] 本機匯出之比賽影片／文字紀錄 JSON (6,494L)
│   ├── gemini_manifests/                 # [版控] 去敏 pa_clips_manifest 快取與索引 (86 檔 / 5.01 MB)
│   ├── review_pages/                     # [版控] 單場審核 JSON 與全庫總表 (192 檔 / 753.1 KB)
│   ├── raw_html/                         # [忽略] myscore.games 原始 HTML 快取 (399 檔 / 9.65 MB)
│   ├── transcripts/                      # [忽略] faster-whisper 逐字稿快取 (185 檔 / 47.83 MB)
│   ├── video_timelines/                  # [忽略] Scorebug 視覺時間軸快取 (185 檔 / 53.68 MB)
│   ├── vlm_cache/                        # [忽略] 軌道 C Gemini VLM 判讀快取 (33 檔 / 0.80 MB)
│   ├── audios_export/                    # [忽略] 批次匯出之比賽音軌 .m4a (13 檔 / 1.00 GB)
│   ├── poc_scorebug/                     # [忽略] Scorebug PoC 實驗輸出 (13 檔 / 7.22 MB)
│   ├── poc_eval/                         # [忽略] 辨識方法評估報告與差異分析 (52 檔 / 37.24 MB)
│   └── tmp_poc_videos/                   # [忽略] PoC 暫存影片目錄 (1 檔 / 28.44 MB)
├── docs/
│   ├── GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md # [版控] 新場次入列 Sheet 與 Sheets API 授權指南
│   └── HIGHLIGHTS_AUTO_UPLOAD_SETUP.md   # [版控] Google OAuth、雙 Token 與精華自動上傳設定手冊
├── notebooks/
│   ├── colab_clips_auto_sync.ipynb       # [版控] 全雲端 Colab GPU + Muse 影片自動同步發布 (13 cells)
│   ├── colab_highlights_merge.ipynb      # [版控] Colab 免費 CPU 多段精華一鍵批次合併 (13 cells)
│   └── colab_pipeline_runner.ipynb       # [版控] Colab GPU 三軌辨識執行器 (13 cells)
├── scripts/                              # 雲端排程、編排與輔助工具 (14 檔)
│   ├── analyze_colab_realign.py          #   Colab 重辨識前後量化分析報告
│   ├── cloud_clips_update.py             #   Colab/Modal 共用雲端更新與 Git 推送編排器
│   ├── compare_clip_methods.py           #   離線比較多種片段辨識方法
│   ├── download_match_audios.py          #   本機批次下載比賽純音軌 (.m4a)
│   ├── download_match_videos.py          #   本機批次下載比賽 MP4（含音軌驗證）
│   ├── export_match_links.py             #   匯出比賽連結與 Gemini 提示詞
│   ├── export_yt_cookies.py              #   YouTube Cookies 匯出與驗證工具
│   ├── modal_clips_scheduler.py          #   Modal Serverless GPU 兩階段省費排程
│   ├── realign_all_matches.py            #   本機一鍵全庫三軌重算與審核頁重建
│   ├── setup_google_oauth.py             #   一次性本機 Google OAuth 2.0 授權工具（含 Sheets scope）
│   ├── sync_colab_outputs.py             #   Colab 運算結果安全同步回本機
│   └── gas/
│       ├── README.md                     #   GAS 每日定時觸發與精華觸發設定指南
│       ├── trigger_update_data.gs        #   GAS 呼叫 update-data.yml workflow_dispatch
│       └── trigger_sync_highlights.gs    #   GAS 雙分頁聯掃觸發 sync-highlights.yml
├── src/                                  # Python 後端核心與影片管線模組 (24 檔)
│   ├── __init__.py
│   ├── seed_loader.py                    #   種子 CSV 解析
│   ├── discovery.py                      #   myscore.games 新賽事自動探索
│   ├── fetch.py                          #   禮貌爬蟲與快取（>=1.5s）
│   ├── parse.py                          #   離線 HTML 解析、歸戶、出局數轉換與改期去重
│   ├── db.py                             #   SQLite Schema (16 表 + 2 Views)
│   ├── verify.py                         #   自動化數據邏輯與外鍵交叉驗算
│   ├── export_json.py                    #   匯出 pirates.json
│   ├── youtube_sync.py                   #   YouTube 兩頻道同步（抗 Bot 多層備援）
│   ├── youtube_match.py                  #   YouTube 影片與賽程智慧配對
│   ├── batch_queue_enqueue.py            #   新完賽文字紀錄偵測與跨雙分頁入列 Google Sheet
│   ├── highlights_merge.py               #   多段精華無損合併引擎（本機＋Drive API 雙模式）
│   ├── highlights_sync.py                #   Drive 精華上傳、碎段防誤傳、Manifest 同步與回寫 Sheet
│   ├── highlights_match.py               #   精華檔名解析、三層配對與標題組裝
│   ├── match_events.py                   #   單場攻守表與逐打席文字紀錄解析
│   ├── clips_manifest.py                 #   Track M 純標準庫 Manifest 快速通道
│   ├── clips_scorebug.py                 #   軌道 A：Scorebug 視覺狀態機 OCR
│   ├── clips_asr.py                      #   軌道 B-0/B：faster-whisper 語音半局與 DP 精修
│   ├── clips_vlm_fallback.py             #   軌道 C：Targeted VLM Fallback 與 OpenCV 微調
│   ├── clips_pipeline.py                 #   四模式球員影片定位整合管線
│   ├── import_gemini_manifest.py         #   歷史 Gemini Manifest 批次校準工具
│   ├── audit_match_clips.py              #   單場時間軸品質審核引擎
│   ├── export_pbp_review.py              #   MWG 單場 GameDay 複刻網頁與精華膠囊產生器
│   └── export_clips_json.py              #   匯出 player-clips.json
├── tests/                                # Python 離線單元與整合測試 (25 檔)
│   ├── test_analyze_colab_realign.py
│   ├── test_asr_half_anchor.py
│   ├── test_audit_match_clips.py
│   ├── test_batch_queue_enqueue.py
│   ├── test_clips_manifest.py
│   ├── test_clips_p1.py
│   ├── test_cloud_clips_update.py
│   ├── test_colab_gpu_runner.py
│   ├── test_download_match_audios.py
│   ├── test_download_match_videos.py
│   ├── test_export_match_links.py
│   ├── test_fetch.py
│   ├── test_highlights_match.py
│   ├── test_highlights_merge.py
│   ├── test_highlights_sync.py
│   ├── test_import_gemini_manifest.py
│   ├── test_match_events.py
│   ├── test_modal_clips_scheduler.py
│   ├── test_muse_unplayed_downloader.py  #   [未追蹤]
│   ├── test_parse_matches.py
│   ├── test_phase3_automation.py
│   ├── test_sync_colab_outputs.py
│   ├── test_vlm_fallback.py
│   ├── test_youtube_match.py
│   └── test_youtube_sync.py
├── web/                                  # MWG 1.0 現代靜態前端戰情看板 (Vite + Vanilla TS)
│   ├── index.html
│   ├── package.json
│   ├── package-lock.json
│   ├── tsconfig.json
│   ├── vite.config.ts                    #   base: "./" 相容 GitHub Pages
│   ├── vite-plugin-local-clips.ts        #   本機 DEV 專屬影片更新 API 中介層
│   ├── node_modules/                     #   [忽略] 前端相依套件
│   ├── dist/                             #   [忽略] Vite 正式建置輸出
│   ├── public/
│   │   ├── favicon.svg
│   │   ├── data/
│   │   │   ├── pirates.json              #   [版控] 戰情統計靜態 JSON (445.7 KB)
│   │   │   └── player-clips.json         #   [版控] 球員影片集合靜態 JSON (4.06 MB)
│   │   └── gameday/                      #   [版控] 190 場 MWG 單場複盤靜態 HTML (15.74 MB)
│   └── src/
│       ├── main.ts                       #   進入點、雙資料載入、路由與主題
│       ├── types/data.ts                 #   全域資料契約與型別定義
│       ├── core/
│       │   ├── stats.ts                  #   棒球純函式計算引擎
│       │   ├── filters.ts                #   索引、全域篩選與內戰視角聚合
│       │   ├── store.ts                  #   全域狀態與 URL Query 雙向同步
│       │   └── csv.ts                    #   UTF-8 BOM CSV 下載工具
│       ├── components/
│       │   ├── header.ts                 #   標題列、亮暗切換與 DEV 捷徑
│       │   ├── filter-bar.ts             #   桌面篩選列與手機原生 <dialog> 抽屜
│       │   ├── tabs.ts                   #   WAI-ARIA 五大頁籤切換
│       │   ├── data-table.ts             #   可排序、凍結欄與拖曳欄序數據表
│       │   ├── player-combobox.ts        #   IME 安全球員搜尋選單
│       │   ├── charts.ts                 #   Chart.js 樹搖折線圖封裝
│       │   └── local-clips-updater.ts    #   [DEV] 本機一鍵影片更新對話框
│       ├── views/
│       │   ├── overview.ts               #   Tab 1：分隊戰情總覽
│       │   ├── leaderboards.ts           #   Tab 2：投打排行榜
│       │   ├── player-profile.ts         #   Tab 3：球員跨屆成長檔案
│       │   ├── opponents.ts              #   Tab 4：賽程戰果與對手分析（含 Gameday／精華連結）
│       │   └── player-clips.ts           #   Tab 5：球員影片集合
│       ├── styles/
│       │   ├── tokens.css                #   黑／金／白 Design Tokens 與光暗主題
│       │   ├── reset.css                 #   現代 CSS Reset
│       │   ├── layout.css                #   頁面骨架與容器佈局
│       │   └── components.css            #   共用互動元件樣式
│       └── tests/
│           ├── stats.test.ts             #   Vitest 算式與 SQLite Views 對齊測試
│           └── local-clips-plugin.test.ts#   本機 Vite 外掛邏輯單元測試
├── .env                                  # [忽略] 本機環境變數與 API / OAuth 密鑰
├── .gitignore                            # Git 忽略與例外保留規則
├── AGENTS.md                             # 專案規範、爬蟲紅線、數據鐵則與驗證閘道
├── ARCHITECTURE.md                       # 系統架構、資料流與 SQLite ER 圖總覽
├── PROJECT_FILES.md                      # 本檔案：專案程式碼與檔案清單
├── README.md                             # 專案導覽與快速上手指南
├── PLAYER_CLIPS_IDENTIFICATION.md        # 球員影片三軌辨識邏輯與參數總覽
├── PLAYER_CLIPS_IMPROVEMENT_SPEC.md      # 影片辨識管線進階優化規格書
├── COLAB_GPU_RUNNER_SPEC.md              # Colab GPU 雲端加速管線規格書
├── IMPLEMENTATION_PLAN_MWG.md            # MWG 1.0 前端遷移實行計畫
├── IMPLEMENTATION_PLAN_PLAYER_CLIPS.md   # 第五頁籤「球員影片集合」實行計畫
├── IMPLEMENTATION_PLAN_LOCAL_CLIPS_SYNC.md # 本機網頁一鍵「更新影片片段」實行計畫
├── IMPLEMENTATION_PLAN_VLM_FALLBACK.md   # 軌道 C Targeted VLM Fallback 實行計畫
├── IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md # 全雲端更新影片片段與 GameDay 實行計畫 v2
├── IMPLEMENTATION_PLAN_MODAL_CLIPS_SCHEDULE.md # Modal Serverless GPU 排程實行計畫
├── IMPLEMENTATION_PLAN_HIGHLIGHTS_AUTO_UPLOAD.md # 賽事精華自動上傳 YouTube 實行計畫
├── IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md # Track M Manifest 免三軌快速通道實行計畫
├── IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md # 新賽事入列 Sheet、Gmail Monitor 派工與無損合併整合實行計畫
├── CLOUD_CLIPS_SYNC_HARDENING_SPEC.md    # [未追蹤] 全雲端更新補強規格書
├── PLAYER_CLIPS_AUDIT_AND_IMPROVEMENT_PLAN.md # [未追蹤] 審核錯誤分析與改善方案
├── YTtoGoogleDrive.MD                    # [未追蹤] YouTube 轉存 Google Drive 規格
├── YTtoGoogleDrive_MUSE.MD               # [未追蹤] Meta Muse 版歸檔規格
├── requirements-crawler.txt              # 核心爬蟲與基礎管線依賴
├── requirements-clips.txt                # 影片三軌（OpenCV / Whisper / OCR / GenAI）依賴
├── requirements-highlights.txt           # Google Drive / Sheets / YouTube API 精華同步依賴
├── skills-lock.json                      # 外部技能鎖定檔（3 套技能）
├── run_pipeline.py                       # 核心數據管線總入口
├── run_pipeline_parse_only.bat           # Windows 離線解析批次腳本
├── run_web_dev.bat                       # Windows 一鍵啟動新版前端預覽
├── update_all.bat                        # Windows 一鍵更新當季戰績並推送 main
└── update_full_discovery.bat             # Windows 全面探索新賽事並推送 main
```

---

## 三、分層檔案與程式碼詳細清單

### 3.1 根目錄文件、規格／實行計畫、依賴與 Windows 批次腳本

#### 入口、依賴、設定與 Windows 批次腳本

| 檔案路徑 | 行數 / 大小 | 版控 | 職責說明與重點摘要 |
| :--- | :---: | :---: | :--- |
| `run_pipeline.py` | 169L / 7.3 KB | 已追蹤 | 數據管線總入口（探索 → 下載 → 解析 → YouTube／精華配對 → 驗算 → JSON 匯出）；含 `resolve_current_year_season()`、`run_pipeline()`、`main()` |
| `run_web_dev.bat` | 28L / 803 B | 已追蹤 | Windows 一鍵啟動 `web/` Vite 開發伺服器並自動開啟瀏覽器 |
| `update_all.bat` | 63L / 1.6 KB | 已追蹤 | Windows 一鍵執行 `run_pipeline.py --auto-current`、提交並推送 `main` |
| `update_full_discovery.bat` | 66L / 1.8 KB | 已追蹤 | Windows 一鍵執行 `--discover --refresh-year 2026`、錯誤中止防呆並推送 `main`（顯示 GitHub Pages 網址） |
| `run_pipeline_parse_only.bat` | 15L / 499 B | 已追蹤 | Windows 離線重跑快取解析批次檔（使用 `cd /d "%~dp0"`） |
| `requirements-crawler.txt` | 5L / 84 B | 已追蹤 | 爬蟲依賴：`httpx`、`beautifulsoup4`、`lxml`、`tenacity`、`yt-dlp` |
| `requirements-clips.txt` | 13L / 587 B | 已追蹤 | 三軌影片依賴：`yt-dlp`、`opencv-python-headless`、`faster-whisper`、`pypinyin`、`rapidocr-onnxruntime`（非 Windows）、`winrt-*`（Windows）、`google-genai` |
| `requirements-highlights.txt` | 5L / 136 B | 已追蹤 | 精華同步依賴：`google-api-python-client`、`google-auth`、`google-auth-oauthlib`、`google-auth-httplib2`、`python-dotenv` |
| `.gitignore` | 59L / 1.1 KB | 已追蹤 | 忽略 `.venv`、大型快取（`raw_html`、`transcripts`、`video_timelines`、`vlm_cache`、`audios_export`）、`OLD/`、`.env`；例外保留 `pirates.db`、`pirates.json`、`player-clips.json`、`player_clip_overrides.csv` |
| `skills-lock.json` | 26L / 982 B | 已追蹤 | 外部技能鎖定檔：`gemini-api-cli`、`gemini-api-dev`、`modern-web-guidance` |
| `.env` | 7L / 631 B | 忽略 | 本機環境變數與密鑰（不納入版控） |

#### 專案規範、架構文件與實行計畫書

| 檔案路徑 | 行數 / 大小 | 版控 | 主題說明 |
| :--- | :---: | :---: | :--- |
| `README.md` | 162L / 12.8 KB | 已追蹤 | 專案介紹、五大頁籤與多軌／精華自動化特色、快速上手、強制驗證閘道與雲端排程／Pages 部署說明 |
| `AGENTS.md` | 33L / 3.5 KB | 已追蹤 | 專案開發規範：環境與繁中要求、爬蟲紅線、棒球數據鐵則、MWG 開發規範與強制驗證閘道 |
| `ARCHITECTURE.md` | 387L / 28.1 KB | 已追蹤 | 系統架構、五大子系統 Mermaid 流程圖、三頁雙佇列狀態機、SQLite ER 圖與驗證閘道總覽 |
| `PROJECT_FILES.md` | 543L / 56.9 KB | 已追蹤 | 專案程式碼與檔案清單（本文件） |
| `PLAYER_CLIPS_IDENTIFICATION.md` | 149L / 19.0 KB | 已追蹤 | 球員影片片段三軌辨識邏輯、方法定義與信心度參數總覽 |
| `PLAYER_CLIPS_IMPROVEMENT_SPEC.md` | 163L / 14.6 KB | 已追蹤 | 球員影片辨識管線進階優化規格書 |
| `COLAB_GPU_RUNNER_SPEC.md` | 102L / 8.2 KB | 已追蹤 | Google Colab GPU 雲端加速三軌辨識管線規格書 |
| `IMPLEMENTATION_PLAN_MWG.md` | 379L / 19.4 KB | 已追蹤 | MWG 1.0 現代靜態前端遷移實行計畫 |
| `IMPLEMENTATION_PLAN_PLAYER_CLIPS.md` | 274L / 22.1 KB | 已追蹤 | 第五頁籤「球員影片集合」雙軌定位實行計畫 |
| `IMPLEMENTATION_PLAN_LOCAL_CLIPS_SYNC.md` | 75L / 5.8 KB | 已追蹤 | 本機網頁一鍵「更新影片片段」實行計畫 |
| `IMPLEMENTATION_PLAN_VLM_FALLBACK.md` | 145L / 22.1 KB | 已追蹤 | 軌道 C Targeted VLM Fallback ＋ OpenCV ±2s 微調實行計畫 |
| `IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md` | 102L / 10.9 KB | 已追蹤 | 全雲端「更新影片片段與 GameDay 網頁」實行計畫 v2 |
| `IMPLEMENTATION_PLAN_MODAL_CLIPS_SCHEDULE.md` | 166L / 13.7 KB | 已追蹤 | Modal Serverless GPU 全自動雲端排程實行計畫與維運手冊 |
| `IMPLEMENTATION_PLAN_HIGHLIGHTS_AUTO_UPLOAD.md` | 218L / 20.1 KB | 已追蹤 | 賽事精華影片自動上傳 YouTube 並回寫戰情看板實行計畫 |
| `IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md` | 487L / 60.9 KB | 已追蹤 | Track M「Manifest 免三軌快速通道」實行計畫（定稿 v2.1） |
| `IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md` | 524L / 59.7 KB | 已追蹤 | 新賽事自動入列 Google Sheet、Gmail Monitor 派工與多段精華無損合併整合實行計畫（v2.2 已實作） |
| `CLOUD_CLIPS_SYNC_HARDENING_SPEC.md` | 128L / 10.1 KB | 未追蹤 | 全雲端更新漏洞與風險加固規格書（工作文件） |
| `PLAYER_CLIPS_AUDIT_AND_IMPROVEMENT_PLAN.md` | 114L / 11.4 KB | 未追蹤 | 180 場審核結果錯誤分析與分階段改善方案（工作文件） |
| `YTtoGoogleDrive.MD` | 158L / 8.3 KB | 未追蹤 | YouTube 轉存 Google Drive 無伺服器下載器規格書 |
| `YTtoGoogleDrive_MUSE.MD` | 24L / 1.3 KB | 未追蹤 | YouTube 安全歸檔與摘要（Meta Muse 版）規格書 |

---

### 3.2 Python 後端核心數據管線（`src/`，8 支）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心函式 / 類別 |
| :--- | :---: | :--- | :--- |
| `src/__init__.py` | 1L / 49 B | `src` Python 套件標記檔 | — |
| `src/seed_loader.py` | 134L / 3.9 KB | 讀取並解析 `data/海盜隊網頁標題.csv`，萃取年度、賽季、盃賽類型、年齡層與分組 | `extract_league_meta`, `classify_team_group`, `load_seeds` |
| `src/discovery.py` | 234L / 9.1 KB | 連線探索 `myscore.games` 新屆賽事連結，增量維護種子 CSV | `clean_link_text`, `extract_links_from_html`, `fetch_page`, `extract_titles_from_html`, `get_existing_urls`, `discover_pirate_links` |
| `src/fetch.py` | 231L / 8.3 KB | 禮貌網頁爬蟲，單線程循序、`>= 1.5s` 間隔、容錯熔斷並快取至 `data/raw_html/` | `fetch_url`, `fetch_and_cache`, `fetch_all`, `main` |
| `src/parse.py` | 992L / 33.8 KB | 離線解析 HTML 快取（教練、名單、賽程、攻守數據、盜壘榜），以 `player_uid` 歸戶、轉換整數 `outs`，並支援同 `boxscore_url` 官網改期去重原地更新 | `parse_coaches`, `parse_roster`, `parse_matches`, `resolve_player`, `parse_batting_stats`, `parse_pitching_stats`, `parse_top10_sb`, `upsert_team_matches`, `parse_and_store_team`, `parse_all`, `main` |
| `src/db.py` | 376L / 16.9 KB | 初始化 SQLite Schema（開啟 `PRAGMA foreign_keys = ON`），定義 16 資料表與 2 生涯統計 Views | `get_db_connection`, `init_db` |
| `src/verify.py` | 519L / 23.0 KB | 自動化交叉驗算閘道（外鍵、同名隔離、出局數、0 局責失、內戰視角、排除教練拋打等） | `VerificationRunner`, `main` |
| `src/export_json.py` | 419L / 15.6 KB | 以唯讀連線讀取 `data/pirates.db`，預判 `pirate_side` 並匯出 `web/public/data/pirates.json` | `get_readonly_connection`, `resolve_pirate_side`, `build_dataset`, `export_json`, `main` |

---

### 3.3 YouTube 影片、新賽事入列、賽事精華與多軌球員影片引擎（`src/`，16 支）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心函式 / 類別 |
| :--- | :---: | :--- | :--- |
| `src/youtube_sync.py` | 1,149L / 44.4 KB | 掃描兩 YouTube 頻道「海盜」比賽影片至 `data/youtube_videos.json`；內建 Watch / Next / RSS / API / `yt-dlp` 多層抗 Bot 備援 | `normalize_text`, `contains_pirates`, `extract_part_label`, `is_obvious_non_match_title`, `classify_match_video`, `fetch_watch_metadata`, `fetch_next_metadata`, `fetch_channel_rss_metadata`, `fetch_video_metadata_api`, `fetch_video_metadata_ytdlp`, `list_channel_pirate_entries`, `list_channel_search_pirate_entries`, `load_youtube_cache`, `save_youtube_cache`, `sync_youtube_videos`, `main` |
| `src/youtube_match.py` | 947L / 35.5 KB | YouTube 影片與 `matches` 多維度評分對齊，支援人工覆寫表與補傳完整版自動替換，匯出配對報表 | `MatchEvent`, `normalize_team_name`, `strip_team_suffix`, `extract_pirate_color`, `extract_pirate_subtag`, `parse_video_title`, `score_video_against_event`, `load_match_events`, `ensure_overrides_template`, `load_manual_overrides`, `match_and_store_videos`, `main` |
| `src/batch_queue_enqueue.py` | 1,008L / 36.8 KB | 偵測新完賽且具實質逐打席文字紀錄（`match_events > 0`）之場次，跨雙分頁聯集去重後透過 Sheets API `values.append` 安全入列 `new_games_queue`（`N001+`），遵守 `CONFIG` 暫停與熔斷契約 | `sanitize_game_name`, `normalize_game_date`, `extract_official_game_id`, `extract_all_youtube_ids`, `resolve_job_id_prefix`, `parse_max_job_number`, `format_job_id`, `build_sheets_service`, `read_sheet_queues_and_config`, `detect_enqueue_candidates`, `format_queue_row`, `append_queue_rows`, `sync_new_matches_to_sheet`, `main` |
| `src/highlights_merge.py` | 1,336L / 52.4 KB | 多段賽事精華影片無損合併引擎（本機／Colab `--stage-local-dir` 兩段式暫存 ＋ Drive API v3 雙模式）；支援三種分段命名、三層權威排序、`ffmpeg -c copy`＋重編碼備援、`ffprobe` 驗收、原子寫入與型態 B 碎段自動收攏 | `MergeError`, `MergeIntegrityError`, `MergeVerificationError`, `is_segment_video_filename`, `is_temp_merge_filename`, `is_main_highlight_video_filename`, `validate_pa_clips_manifest`, `check_local_stability`, `check_drive_stability`, `resolve_segment_order`, `write_safe_concat_list`, `probe_video_info`, `verify_merged_output`, `run_ffmpeg_concat`, `merge_highlights`, `main` |
| `src/highlights_sync.py` | 1,590L / 62.9 KB | Google Drive API v3／本機目錄精華影片上傳 YouTube（碎段防誤傳過濾、選配 `--auto-merge`、`--max-uploads 25`、雙 Token 品牌帳戶、16 MB 分塊、配額中止保護），支援雙分頁聯掃 `--writeback-sheet` 回寫 `Q`/`R` 欄與同步去敏 Manifest | `QuotaExceededError`, `build_google_credentials`, `build_google_services`, `build_drive_and_youtube_services`, `list_drive_highlight_files`, `list_local_highlight_files`, `load_manifest_index`, `save_manifest_index`, `list_drive_manifest_files`, `list_local_manifest_files`, `sync_gemini_manifests`, `download_drive_file`, `upload_video_to_youtube`, `add_video_to_playlist`, `ensure_drive_uploaded_folder`, `move_drive_file_to_uploaded`, `move_local_file_to_uploaded`, `build_sheets_service` 等（共 21 符號） |
| `src/highlights_match.py` | 1,079L / 41.0 KB | 純離線解析精華檔名、三層賽程配對（精準鍵 → 同日結構化檔名 → 人工覆寫）、自動組裝 YouTube 標題與說明，寫入 `highlight_videos` / `match_highlights` | `load_highlights_cache`, `save_highlights_cache`, `parse_highlight_filename`, `score_highlight_against_event`, `resolve_highlight_event`, `build_highlight_youtube_metadata`, `match_and_store_highlights`, `main` |
| `src/match_events.py` | 1,266L / 52.0 KB | 下載與解析官網單場 `show_record.php` / `show_text.php`，萃取打席、投球、守備事件與先發打序（含同名拆帳與半成品快取偵測） | `extract_site_match_id`, `clean_text`, `normalize_team_name`, `split_jersey_and_name`, `parse_show_record_html`, `summarize_pa_result`, `parse_show_text_html`, `extract_all_players_involvement`, `fetch_and_parse_matches`, `main` |
| `src/clips_manifest.py` | 1,276L / 53.2 KB | **Track M（純標準庫免三軌快速通道）**：白名單去敏、跨片半局拼合、同名時序消歧、晚開播豁免、`skipped_halves` 漏錄保護、物理空窗內插與跨半局夾擠 | `extract_youtube_video_id`, `normalize_half_label`, `format_half_label_zh`, `sanitize_manifest_payload`, `load_manifest_cache_by_video_id`, `match_non_pa_event`, `align_pa_sequence_with_batters`, `check_game_manifest_eligibility`, `align_game_from_manifests` |
| `src/clips_scorebug.py` | 1,819L / 75.2 KB | **軌道 A（視覺狀態機）**：RapidOCR（GPU/Linux）或 WinRT OCR（Windows）掃描記分板、3 幀多數決清洗、出局數分桶與 B-S 歸零定位 | `get_tmp_media_dir`, `ScorebugOCR`, `find_cached_video`, `download_temp_video`, `scan_video_scorebug`, `clean_scorebug_timeline`, `store_scorebug_segments_to_db`, `align_game_all_players`, `ensure_scorebug_scans` |
| `src/clips_asr.py` | 3,417L / 138.1 KB | **軌道 B-0 & B（語音精修）**：`faster-whisper` 逐字稿轉錄、靜音幻覺過濾、無 Scorebug 半局重建、打擊／投球／守備三通道 DP 精修與姓名遮罩 | `build_player_matcher`, `detect_transcript_halves`, `infer_half_segments_from_transcript`, `compute_speech_quality`, `infer_missing_half_segments_constrained`, `mask_matched_names_in_text`, `compute_missing_windows`, `find_cached_audio`, `download_temp_audio`, `refine_clips_with_asr` |
| `src/clips_vlm_fallback.py` | 1,743L / 72.4 KB | **軌道 C（Targeted VLM Fallback）**：針對無 Scorebug 且 ASR 覆蓋 `<50%` 盲區，產出 3×3 九宮格交由 Gemini VLM 判讀並搭配 OpenCV ±2s 微調 | `detect_blind_windows`, `build_contact_sheets`, `compute_grid_hit_rate`, `parse_vlm_response_json`, `call_vlm_on_sheets`, `refine_event_sec_with_opencv`, `estimate_blind_window_cv_only`, `refine_clips_with_vlm_fallback` |
| `src/clips_pipeline.py` | 1,762L / 79.4 KB | 四模式（`--manifest-mode only/auto/off`）整合管線：輕量 CI 安全匯入、串接 Track M 或 A/B/C、加權 LIS 單調性防呆、人工覆寫套用與 DB 入庫 | `ensure_overrides_template`, `apply_manual_overrides`, `propagate_manual_anchors`, `store_player_clips_to_db`, `run_clips_pipeline`, `main` |
| `src/import_gemini_manifest.py` | 1,030L / 40.4 KB | 歷史 `pa_clips_manifest.json` 批次校準匯入工具（採「只修偏差、不退化」原則冪等寫入覆寫 CSV 與 DB） | `ensure_overrides_template`, `CalibrationCandidate`, `MatchCalibrationSummary`, `discover_manifest_paths`, `evaluate_manifest_file`, `merge_overrides_csv`, `apply_updates_to_db`, `write_report_csv`, `print_calibration_report`, `run_import`, `build_arg_parser`, `main` |
| `src/audit_match_clips.py` | 1,148L / 52.9 KB | 單場與全庫時間軸品質審核引擎（檢測時間倒置、半局過短、事件壓縮、缺海盜片段等，支援 `gemini_manifest` 豁免規則） | `fmt_mmss`, `half_label_zh`, `AuditFinding`, `MatchAuditReport`, `load_match_audit_inputs`, `audit_match_timeline`, `audit_match`, `main` |
| `src/export_pbp_review.py` | 2,201L / 80.3 KB | 離線複刻 `show_text.php` 產出 MWG 1.0 單場 GameDay 靜態網頁（附 YouTube 秒數連結、審核總覽與賽事精華膠囊，檔名主鍵防內戰覆寫） | `build_gameday_stem`, `render_pbp_review_html`, `generate_pbp_review`, `generate_all_pbp_reviews`, `sync_gameday_highlights`, `main` |
| `src/export_clips_json.py` | 254L / 10.1 KB | 從 SQLite 匯出第五頁籤靜態資料集至 `web/public/data/player-clips.json` | `fmt_mmss`, `build_clips_dataset`, `export_clips_json`, `main` |

---

### 3.4 雲端排程、編排腳本、Notebooks 與手冊（`scripts/` 14 檔、`notebooks/` 3 檔、`docs/` 2 檔）

| 檔案路徑 | 行數 / 大小 | 版控 | 職責說明與核心符號 |
| :--- | :---: | :---: | :--- |
| `scripts/cloud_clips_update.py` | 2,370L / 102.2 KB | 已追蹤 | Colab／Modal 共用全雲端編排腳本：Git 拉取、Drive 快取軟連結、Muse 影片池整合、三軌執行、GameDay 重繪、`verify.py`、SQLite WAL 收斂、併發衝突偵測與白名單推送（30 個頂層符號） |
| `scripts/modal_clips_scheduler.py` | 1,023L / 41.1 KB | 已追蹤 | Modal Serverless GPU 兩階段省費排程（CPU 守門每日 09:50 `rclone lsjson` 零流量判定 ＋ 按需 L4 GPU Worker ＋ `rclone copy --update` 回寫） |
| `scripts/setup_google_oauth.py` | 286L / 11.9 KB | 已追蹤 | 一次性本機 Google OAuth 2.0 授權與驗證工具（`--mode drive` 採最小 `DRIVE_SCOPES` 含 `drive`＋`spreadsheets`；`--mode youtube` 取得品牌帳戶 Token） |
| `scripts/gas/trigger_update_data.gs` | 206L / 7.5 KB | 已追蹤 | Google Apps Script 每日定時呼叫 GitHub `update-data.yml` `workflow_dispatch` API 腳本 |
| `scripts/gas/trigger_sync_highlights.gs` | 586L / 21.3 KB | 已追蹤 | GAS 雙分頁聯掃事件觸發器（`SYNC_HL_` 命名隔離支援併入 `Code.gs` 同專案部署；預檢 `uploaded/` 並呼叫 `sync-highlights.yml`） |
| `scripts/gas/README.md` | 109L / 8.4 KB | 已追蹤 | GAS 雙觸發器（`trigger_update_data.gs` ＋ `trigger_sync_highlights.gs`）部署與排錯指南 |
| `scripts/download_match_videos.py` | 728L / 27.3 KB | 已追蹤 | 本機批次下載比賽 YouTube MP4（強制含視訊與音軌驗證）至 Google Drive 預載目錄 |
| `scripts/download_match_audios.py` | 755L / 29.6 KB | 已追蹤 | 本機批次下載比賽純音軌（`.m4a` ＋ `ffprobe` 驗收）供上傳 Drive / Colab 使用 |
| `scripts/export_yt_cookies.py` | 238L / 8.7 KB | 已追蹤 | YouTube Cookies 本機匯出與格式驗證輔助工具 |
| `scripts/realign_all_matches.py` | 392L / 15.4 KB | 已追蹤 | 本機一鍵全庫三軌時間軸重算、審核頁重建與 Drive 同步工具 |
| `scripts/sync_colab_outputs.py` | 723L / 25.0 KB | 已追蹤 | Colab 運算結果（JSON、快取、`pirates.db` 自動備份）安全同步回本機工具 |
| `scripts/analyze_colab_realign.py` | 828L / 32.9 KB | 已追蹤 | Colab 重辨識前後（Before vs After）量化分析、單調性稽核與 Markdown/CSV 差異報表 |
| `scripts/compare_clip_methods.py` | 540L / 24.7 KB | 已追蹤 | 完全離線比較單一球員片段多種辨識方法之評估工具 |
| `scripts/export_match_links.py` | 404L / 14.8 KB | 已追蹤 | 從 SQLite 匯出各場次 YouTube 連結、文字紀錄連結與 Gemini 任務提示詞（產出 `data/match_video_pbp_links.*`） |
| `notebooks/colab_clips_auto_sync.ipynb` | 496L / 27.1 KB | 已追蹤 | Google Colab 全雲端「更新影片片段與 GameDay 網頁」一鍵發布 Notebook（13 cells，整合 Muse 影片源） |
| `notebooks/colab_highlights_merge.ipynb` | 338L / 14.5 KB | 已追蹤 | Google Colab 免費標準 CPU 一鍵批次無損合併 Notebook（13 cells，強制 `--stage-local-dir` 避開 FUSE、選配 `GITHUB_PAT` 觸發上傳與安全卸載） |
| `notebooks/colab_pipeline_runner.ipynb` | 466L / 26.1 KB | 已追蹤 | Google Colab GPU 三軌辨識加速執行 Notebook（13 cells，RapidOCR + CUDA） |
| `docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md` | 121L / 6.4 KB | 已追蹤 | 賽事精華自動上傳 YouTube 設定手冊（OAuth 同意畫面發布、雙 Token、Secrets、單場試跑與常見問題排除） |
| `docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md` | 156L / 9.8 KB | 已追蹤 | 三頁雙佇列總覽、Google Sheets API 啟用、重跑 OAuth 授權、`GDRIVE_BATCH_QUEUE_SHEET_ID` 與 `batch_queue_enqueue.py` 維運指南 |

---

### 3.5 前端戰情看板與本機開發外掛（`web/`）

#### 3.5.1 組態、外掛與靜態資源

| 檔案路徑 | 行數 / 大小 | 職責說明與重點設定 |
| :--- | :---: | :--- |
| `web/index.html` | 28L / 1.1 KB | SPA 單頁入口 HTML（`lang="zh-Hant"`、響應式 viewport、掛載 `#app`） |
| `web/package.json` | 23L / 462 B | 依賴與腳本（`chart.js`、`vite`、`vitest`、`typescript`）；含 `dev`、`build`、`preview`、`typecheck`、`test` |
| `web/package-lock.json` | 1,694L / 52.8 KB | npm 相依樹鎖定檔 |
| `web/tsconfig.json` | 18L / 452 B | TypeScript 編譯設定（ES2022、`bundler` 解析、嚴格型別檢查） |
| `web/vite.config.ts` | 15L / 341 B | Vite ＋ Vitest 組態（`base: "./"` 相容 GitHub Pages 子路徑部署，掛載 DEV 外掛） |
| `web/vite-plugin-local-clips.ts` | 838L / 29.0 KB | 本機開發模式專屬外掛（`apply: "serve"`、限 `127.0.0.1` / `::1`）：5 步驟執行 `git pull` → `clips_pipeline.py` → GameDay/JSON 同步 → 差異檢查 → 精準 `git push` |
| `web/public/favicon.svg` | 6L / 499 B | 網站向量圖示 |
| `web/public/data/pirates.json` | — / 445.7 KB | 靜態戰情數據與 SQLite Views 基準值（由 `export_json.py` 生成） |
| `web/public/data/player-clips.json` | — / 4.06 MB | 靜態球員影片片段集合（由 `export_clips_json.py` 生成） |
| `web/public/gameday/*.html` | 190 檔 / 15.74 MB | 單場 MWG 逐打席複刻網頁與精華膠囊連結（檔名主鍵 `{league_id}_{site_match_id}_{team_id}.html`） |

#### 3.5.2 應用程式入口、型別與核心計算引擎（`web/src/`）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心匯出 |
| :--- | :---: | :--- | :--- |
| `web/src/main.ts` | 410L / 13.0 KB | 前端進入點：載入雙靜態 JSON、初始化 `AppStore`、組裝 Header/FilterBar/Tabs 與五大視圖、DEV 動態載入 `local-clips-updater.ts` | — |
| `web/src/types/data.ts` | 452L / 10.5 KB | 全域資料契約（`Dataset`、`PlayerClipsDataset`、`ClipAlignMethod`、`COACH_PITCH_UID` 等 37 個型別／常數） | `COACH_PITCH_UID`, `TabId`, `ClipAlignMethod`, `PlayerClipsDataset` 等 |
| `web/src/core/stats.ts` | 149L / 3.9 KB | 棒球純函式計算引擎（AVG / OBP / SLG / OPS / ERA / WHIP / K7 / 整數出局數格式化與 0 局防呆） | `roundTo`, `calcTotalBases`, `calcAvg`, `calcObp`, `calcSlg`, `calcOps`, `formatInnings`, `calcEra`, `calcWhip`, `calcK7`, `calcWinRate`, `formatRate3`, `formatRate2` |
| `web/src/core/filters.ts` | 1,035L / 28.6 KB | 索引建立、全域多維度篩選、海盜內戰勝負視角計算與總覽／排行榜／球員歷屆／對手聚合引擎 | `DatasetIndex`, `createDatasetIndex`, `getFilteredTeamIds`, `evaluateMatchResult`, `computeOverview`, `computeBattingLeaderboard`, `computePitchingLeaderboard`, `computeOpponents`, `getSelectablePlayers`, `getPlayerHistory` 等 |
| `web/src/core/store.ts` | 299L / 8.5 KB | 全域狀態管理器與 URL Query 雙向同步（如 `?tab=player&uid=蔡〇宇_2015-11&era=7`） | `createDefaultFilters`, `resolveDefaultPlayerUid`, `createDefaultState`, `parseStateFromSearch`, `serializeStateToSearch`, `StateListener`, `AppStore` |
| `web/src/core/csv.ts` | 53L / 1.6 KB | 瀏覽器端 UTF-8 BOM（`\uFEFF`）CSV 產生與下載工具 | `escapeCsvCell`, `buildCsvContent`, `downloadCsv` |

#### 3.5.3 共用 UI 元件、五大視圖與樣式系統（`web/src/`）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心匯出 |
| :--- | :---: | :--- | :--- |
| `web/src/components/header.ts` | 312L / 10.4 KB | 頂部標題列、台北時區更新時間、兩態亮暗切換與行動版篩選徽章 | `ResolvedTheme`, `HeaderOptions`, `HeaderController`, `formatTaipeiTimestamp`, `createHeader` |
| `web/src/components/filter-bar.ts` | 390L / 12.4 KB | 桌面篩選列與手機原生 `<dialog closedby="any">` 抽屜篩選器（含 Safari fallback） | `FilterBarOptions`, `FilterBarController`, `countActiveFilterGroups`, `createFilterBar` |
| `web/src/components/tabs.ts` | 170L / 5.0 KB | 遵循 MWG / WAI-ARIA Tabs 鍵盤規範之五大主頁籤元件 | `TabDefinition`, `MAIN_TABS`, `TabsOptions`, `TabsController`, `createTabs` |
| `web/src/components/data-table.ts` | 1,364L / 44.1 KB | 可排序、橫向捲動、首欄凍結並支援拖曳自訂欄位順序之通用數據表 | `SortDirection`, `TableColumn`, `DataTableOptions`, `DataTableController`, `resolveColumnOrder`, `reorderColumnKeys`, `createDataTable` |
| `web/src/components/player-combobox.ts` | 312L / 9.0 KB | 無障礙球員搜尋選單，妥善處理中文注音 IME `composition*` / `isComposing` 並嚴格綁定 `player_uid` | `PlayerComboboxOptions`, `PlayerComboboxController`, `formatPlayerOptionLabel`, `createPlayerCombobox` |
| `web/src/components/charts.ts` | 225L / 5.8 KB | Chart.js 精簡樹搖封裝元件（響應主題 Tokens 之歷屆成長折線圖） | `TrendSeries`, `TrendChartConfig`, `TrendChartController`, `createTrendChart` |
| `web/src/components/local-clips-updater.ts` | 451L / 14.7 KB | 本機開發模式專屬原生 `<dialog>` 互動視窗（觸發與監控 `vite-plugin-local-clips.ts`，正式建置 Tree-Shake 移除） | `LocalClipsUpdaterOptions`, `LocalClipsUpdaterController`, `createLocalClipsUpdater` |
| `web/src/views/overview.ts` | 219L / 5.5 KB | Tab 1：分隊戰情總覽（5 張 KPI 卡片 ＋ 各隊戰績表） | `OverviewViewController`, `createOverviewView` |
| `web/src/views/leaderboards.ts` | 623L / 21.0 KB | Tab 2：投打排行榜（跨季／單季切換、Min PA/IP 滑桿、排除教練拋打、CSV 匯出） | `LeaderboardsViewOptions`, `LeaderboardsViewController`, `createLeaderboardsView` |
| `web/src/views/player-profile.ts` | 511L / 20.0 KB | Tab 3：球員跨屆成長檔案（一鍵複製分享連結、趨勢雙折線圖、逐屆明細與 CSV 匯出） | `PlayerProfileViewOptions`, `PlayerProfileViewController`, `createPlayerProfileView` |
| `web/src/views/opponents.ts` | 469L / 14.3 KB | Tab 4：賽程戰果與對手分析（可拖曳欄序、攻守／文字／戰況／Gameday／原片／賽事精華安全外連） | `OpponentsViewOptions`, `OpponentsViewController`, `OPPONENTS_COLUMN_ORDER_STORAGE_KEY`, `ExternalLinkItem`, `buildExternalLinkItems`, `MATCH_COLUMNS`, `DEFAULT_MATCH_COLUMN_KEYS`, `createOpponentsView` |
| `web/src/views/player-clips.ts` | 709L / 24.8 KB | Tab 5：球員影片集合（依 `player_uid` 檢視打席／投球／守備 YouTube 秒數連結、事件與信心度篩選、CSV 匯出） | `PlayerClipsViewOptions`, `PlayerClipsViewState`, `PlayerClipsViewController`, `createPlayerClipsView` |
| `web/src/styles/tokens.css` | 233L / 8.9 KB | 黑／金／白主題 Design Tokens 與光暗模式變數 | CSS Custom Properties |
| `web/src/styles/reset.css` | 113L / 1.8 KB | 輕量現代 CSS Reset | — |
| `web/src/styles/layout.css` | 170L / 3.1 KB | 頁面骨架、容器寬度與響應式格線 | — |
| `web/src/styles/components.css` | 1,344L / 28.4 KB | 互動元件樣式（最小點擊熱區、焦點外框、`<dialog>` 抽屜、數據表拖曳狀態與頁籤卡片） | — |

---

### 3.6 自動化測試（`tests/` 25 檔 ＋ `web/src/tests/` 2 檔）

| 檔案路徑 | 行數 / 大小 | 版控 | 涵蓋驗證內容 |
| :--- | :---: | :---: | :--- |
| `tests/test_analyze_colab_realign.py` | 271L / 12.3 KB | 已追蹤 | Colab 重辨識前後轉移矩陣、單調性稽核與 Cookies 驗證遮罩 |
| `tests/test_asr_half_anchor.py` | 687L / 37.3 KB | 已追蹤 | 軌道 B-0 ASR 語音半局重建與靜音幻覺過濾 |
| `tests/test_audit_match_clips.py` | 629L / 29.7 KB | 已追蹤 | 全場審核引擎、海盜內戰 Gameday 唯一檔名、精華膠囊渲染與 DB 拆隊回退 |
| `tests/test_batch_queue_enqueue.py` | 570L / 22.8 KB | 已追蹤 | 6 項入列篩選、跨雙分頁聯集去重、`N001+`/`G171+` 雙前綴、`CONFIG` 狀態保護與 OAuth Scopes 驗證 |
| `tests/test_clips_manifest.py` | 820L / 41.1 KB | 已追蹤 | Track M 白名單去敏、跨片拼合、同名消歧、晚開播豁免、漏錄保護與輕量環境匯入 |
| `tests/test_clips_p1.py` | 912L / 49.6 KB | 已追蹤 | P1 雙軌對齊演算法、Scorebug 時間軸與事件匹配 |
| `tests/test_cloud_clips_update.py` | 833L / 34.9 KB | 已追蹤 | 全雲端編排器軟連結、密鑰遮罩、併發衝突中止、Muse 影片池與 Manifest 模式 |
| `tests/test_colab_gpu_runner.py` | 611L / 30.5 KB | 已追蹤 | Colab GPU 雲端加速與雙環境相容性 |
| `tests/test_download_match_audios.py` | 250L / 11.2 KB | 已追蹤 | 本機批次下載比賽純音軌（`.m4a` ＋ `ffprobe` 驗收） |
| `tests/test_download_match_videos.py` | 362L / 16.8 KB | 已追蹤 | 本機批次下載比賽 MP4（強制含音軌驗證） |
| `tests/test_export_match_links.py` | 285L / 10.3 KB | 已追蹤 | `scripts/export_match_links.py` 場次歸併、狀態分類與提示詞格式 |
| `tests/test_fetch.py` | 174L / 7.2 KB | 已追蹤 | 禮貌爬蟲容錯、備援與熔斷機制 |
| `tests/test_highlights_match.py` | 399L / 19.8 KB | 已追蹤 | 賽事精華檔名解析、三層配對、標題組裝與 SQLite/JSON 閉環 |
| `tests/test_highlights_merge.py` | 567L / 24.4 KB | 已追蹤 | 多段精華合併引擎：三種分段命名、三層排序、缺段攔截、型態 B 收攏與 `--stage-local-dir` 兩段式暫存清理 |
| `tests/test_highlights_sync.py` | 1,022L / 45.1 KB | 已追蹤 | Google Drive + YouTube 精華自動上傳、碎段防誤傳、雙分頁回寫與 Manifest 同步 Mock 測試 |
| `tests/test_import_gemini_manifest.py` | 600L / 27.0 KB | 已追蹤 | 歷史 Gemini Manifest DP 對齊、防退化、覆寫冪等性與輕量環境匯入 |
| `tests/test_match_events.py` | 403L / 25.8 KB | 已追蹤 | 單場文字紀錄解析、同名拆帳與半成品快取偵測 |
| `tests/test_modal_clips_scheduler.py` | 352L / 15.0 KB | 已追蹤 | Modal 兩階段 CPU 守門、Track M 免 GPU 分流、`rclone copy` 安全指令與 workflow YAML |
| `tests/test_muse_unplayed_downloader.py` | 722L / 34.4 KB | 未追蹤 | Meta Muse 未開賽比賽影片下載器離線單元測試 |
| `tests/test_parse_matches.py` | 335L / 12.4 KB | 已追蹤 | `parse.py` 同 `boxscore_url` 官網改期去重原地更新、保留影片關聯與內戰隊伍隔離測試 |
| `tests/test_phase3_automation.py` | 144L / 6.5 KB | 已追蹤 | Phase 3 `sync-highlights.yml` 契約與 `trigger_sync_highlights.gs` 語法／契約檢查 |
| `tests/test_sync_colab_outputs.py` | 430L / 17.8 KB | 已追蹤 | Colab 輸出白名單同步、備份命名防撞與損毀檔案攔截 |
| `tests/test_vlm_fallback.py` | 1,322L / 64.0 KB | 已追蹤 | 軌道 C Targeted VLM Fallback、五道寫回閘門與 Scorebug 防呆 |
| `tests/test_youtube_match.py` | 102L / 4.1 KB | 已追蹤 | YouTube 賽程配對與補傳完整版替換 |
| `tests/test_youtube_sync.py` | 337L / 15.1 KB | 已追蹤 | YouTube 同步解析器與抗 Bot 多層備援鏈 |
| `web/src/tests/stats.test.ts` | 811L / 30.7 KB | 已追蹤 | Vitest 棒球算式、篩選聚合、欄位拖曳與 SQLite Views 基準值完全對齊測試 |
| `web/src/tests/local-clips-plugin.test.ts` | 126L / 4.5 KB | 已追蹤 | Vite 本機影片更新外掛參數驗證、JSON 正規化與 Git 暫存白名單測試 |

---

### 3.7 CI/CD 工作流程（`.github/workflows/`，4 檔）

| 檔案路徑 | 行數 / 大小 | 觸發條件與動作 |
| :--- | :---: | :--- |
| `.github/workflows/update-data.yml` | 273L / 11.2 KB | 每日 UTC 01:41（台灣 09:41）排程或手動觸發；條件式同步去敏 Manifest → `run_pipeline.py` → Track M ＋ `export_pbp_review.py --all` ＋ JSON 匯出與 `verify.py` → 條件式執行 `batch_queue_enqueue.py` 入列 `new_games_queue` → 有實質異動才提交 `[skip ci]` 並呼叫 `deploy-web.yml` |
| `.github/workflows/sync-highlights.yml` | 348L / 14.8 KB | **每 3 小時排程（`17 */3 * * *`）** ＋ GAS／手動 `workflow_dispatch`（支援 `auto_merge_segments`、`merge_only`、`writeback_sheet`、`max_uploads=25`、`dry_run`、`subfolder` 等）；安裝 `ffmpeg` 執行 Drive API 無損合併、精華上傳、雙分頁回寫 `Q`/`R` 欄、Track M 與 Gameday 精華膠囊同步後按異動提交並部署 |
| `.github/workflows/trigger-modal-clips.yml` | 102L / 3.3 KB | 手動 `workflow_dispatch`；檢查 Modal Secrets 並執行 `modal run scripts/modal_clips_scheduler.py` |
| `.github/workflows/deploy-web.yml` | 77L / 1.7 KB | `web/**` 異動推送、手動或由上述工作流程 `workflow_call`；執行 `typecheck`、`test`、`build` 並部署至 GitHub Pages |

---

### 3.8 資料檔、產出目錄、備份與本地快取

#### 3.8.1 `data/` 頂層資料檔與版控子目錄

| 路徑 | 數量 / 大小 | 版控 | 職責說明 |
| :--- | :---: | :---: | :--- |
| `data/pirates.db` | 5.20 MB | 已追蹤 | SQLite 核心資料庫（16 資料表 ＋ 2 生涯統計 Views） |
| `data/海盜隊網頁標題.csv` | 42L / 8.5 KB | 已追蹤 | `myscore.games` 歷屆種子網址清單（UTF-8-SIG） |
| `data/youtube_videos.json` | 4,645L / 176.7 KB | 已追蹤 | YouTube 兩頻道含「海盜」影片中繼資料快取 |
| `data/youtube_match_mapping_report.csv` | 202L / 79.8 KB | 已追蹤 | YouTube 原片與賽程配對信心評分報表 |
| `data/youtube_manual_overrides.csv` | 3L / 255 B | 已追蹤 | YouTube 賽程配對人工覆寫表 |
| `data/highlight_videos.json` | 1,266L / 65.8 KB | 已追蹤 | 已上傳賽事精華影片註冊表 |
| `data/highlight_match_mapping_report.csv` | 91L / 42.1 KB | 已追蹤 | 賽事精華與賽程配對報表 |
| `data/highlight_manual_overrides.csv` | 1L / 44 B | 已追蹤 | 賽事精華人工覆寫範本 |
| `data/player_clip_overrides.csv` | 509L / 62.9 KB | 已追蹤 | 球員影片片段最高優先級人工／Gemini 校準覆寫表 |
| `data/match_video_pbp_links.csv` | 550L / 145.8 KB | 未追蹤 | `export_match_links.py` 本機匯出之比賽對照 CSV |
| `data/match_video_pbp_links.json` | 6,494L / 310.8 KB | 未追蹤 | `export_match_links.py` 本機匯出之比賽對照 JSON |
| `data/gemini_manifests/` | 86 檔 / 5.01 MB | 已追蹤 | 去敏後 `pa_clips_manifest` JSON 快取與 `manifest_index.json` |
| `data/review_pages/` | 192 檔 / 753.1 KB | 已追蹤 | 單場審核 `*_audit.json` ＋ `all_matches_audit_summary.{json,csv}` |

#### 3.8.2 `.gitignore` 忽略之本地快取與實驗產物目錄

| 目錄 | 檔案數 / 占用容量 | 說明 |
| :--- | :---: | :--- |
| `data/raw_html/` | 399 檔 / 9.65 MB | `myscore.games` 原始 HTML 快取（離線重跑 `parse.py` 專用） |
| `data/transcripts/` | 185 檔 / 47.83 MB | `faster-whisper` 時間戳逐字稿快取 |
| `data/video_timelines/` | 185 檔 / 53.68 MB | 軌道 A Scorebug 逐秒掃描時間軸快取 |
| `data/vlm_cache/` | 33 檔 / 0.80 MB | 軌道 C Gemini VLM 判讀結果快取 |
| `data/audios_export/` | 13 檔 / 1,019.52 MB | 批次匯出之比賽純音軌（`.m4a`） |
| `data/poc_scorebug/` | 13 檔 / 7.22 MB | Scorebug 實驗輸出 JSON |
| `data/poc_eval/` | 52 檔 / 37.24 MB | 辨識方法比較、全庫重算差異與評估報告 |
| `data/tmp_poc_videos/` | 1 檔 / 28.44 MB | PoC 暫存影片下載目錄 |

---

## 四、系統資料流與模組相依高層架構圖

> 各子系統詳細決策樹、三頁雙佇列優先派發與任務狀態機、三通道無損合併流程、Modal 兩階段排程、前端分層與 SQLite 16 資料表 ER 圖，請參閱 [ARCHITECTURE.md](ARCHITECTURE.md)。

```mermaid
flowchart LR
    subgraph Sub1["核心賽事數據管線 (run_pipeline.py)"]
        SEED["種子 CSV"] --> FETCH["discovery + fetch (>=1.5s)"]
        FETCH --> PARSE["parse.py (歸戶 / outs / 改期去重)"]
        YT["youtube_sync + match"] --> DB["data/pirates.db"]
        PARSE --> DB
        DB --> VERIFY["verify.py"]
        VERIFY --> EXP_JSON["export_json.py"]
    end

    subgraph Sub2["雙佇列自動入列、無損合併與精華同步"]
        DB --> ENQ["batch_queue_enqueue.py"]
        ENQ --> SHEET["Google Sheet 三頁雙佇列 (N001+)"]
        SHEET <--> GEM["跨專案 Code.gs + Gmail Monitor"]
        GEM --> DRV["Google Drive highlights/"]
        DRV --> MRG["highlights_merge.py (三通道)"]
        MRG --> HLS["highlights_sync + match"]
        HLS --> DB
        HLS --> MAN["data/gemini_manifests/ (86)"]
        HLS -.-> SHEET
    end

    subgraph Sub3["多軌影片定位與 GameDay"]
        DB --> ME["match_events.py"]
        MAN --> TM["Track M: clips_manifest.py"]
        ME --> TM
        ME --> ABC["Track A/B/C: scorebug + asr + vlm"]
        TM --> PIPE["clips_pipeline.py + overrides"]
        ABC --> PIPE
        PIPE --> DB
        DB --> AUDIT["audit_match_clips.py"]
        DB --> GDAY["export_pbp_review.py"]
        DB --> EXP_CLIPS["export_clips_json.py"]
    end

    subgraph Sub4["雲端與本機編排"]
        CLOUD["GitHub Actions / 雙 GAS / Modal GPU / Colab / Vite 外掛"] -.-> Sub1
        CLOUD -.-> Sub2
        CLOUD -.-> Sub3
    end

    subgraph Sub5["MWG 1.0 靜態前端 (web/)"]
        EXP_JSON --> PJ["public/data/pirates.json"]
        EXP_CLIPS --> CJ["public/data/player-clips.json"]
        GDAY --> GD_HTML["public/gameday/*.html (190)"]
        PJ --> WEB["main + core + components + 5 views"]
        CJ --> WEB
    end
```

---

## 五、專案維護備註（盤點觀察）

1. **工作區未追蹤檔案盤點**：目前共有 7 個未納入 Git 版控且未被 `.gitignore` 忽略的檔案（`CLOUD_CLIPS_SYNC_HARDENING_SPEC.md`、`PLAYER_CLIPS_AUDIT_AND_IMPROVEMENT_PLAN.md`、`YTtoGoogleDrive.MD`、`YTtoGoogleDrive_MUSE.MD`、`data/match_video_pbp_links.csv`、`data/match_video_pbp_links.json`、`tests/test_muse_unplayed_downloader.py`）；原未追蹤之 `scripts/export_match_links.py` 與 `tests/test_export_match_links.py` 已納入版控。
2. **本機大型音軌目錄**：`data/audios_export/` 內存 13 支 `.m4a`（約 1.00 GB），已正確由 `.gitignore` 排除，僅存放於本機／OneDrive；若空間吃緊可於確認 Google Drive 備份無誤後清理。
