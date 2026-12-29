# 台中小海盜棒球數據庫 — 專案程式碼及檔案清單

> **整理時間**：2026-12-29  
> **專案根目錄**：`c:\Users\chinl\OneDrive\文件\就是棒MWG`  
> **配套文件**：系統架構、六大子系統流程圖與資料庫 ER 圖請參閱 [ARCHITECTURE.md](ARCHITECTURE.md)；開發規範與強制驗證閘道請參閱 [AGENTS.md](AGENTS.md)；Player Reel 與雲端剪輯發布計畫請參閱 [IMPLEMENTATION_PLAN_PLAYER_REEL.md](IMPLEMENTATION_PLAN_PLAYER_REEL.md) 與 [IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md](IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md)；跑壘片段分類與三季合輯打包計畫請參閱 [IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md](IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md)；新賽事自動入列 Google Sheet 與精華自動化設定請參閱 [docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md](docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md)；已上傳精華重切與覆蓋標準作業程序請參閱 [docs/HIGHLIGHTS_RECLIP_SOP.md](docs/HIGHLIGHTS_RECLIP_SOP.md)。  
> **技術架構**：Python 3.11+ 賽事數據／Google Sheet 三頁雙佇列自動入列／三通道多段精華無損合併與上傳／四模式球員影片定位／Player Reel 個人精華產生器、雙雲端發布自動登記與 YouTube 章節同步管線 ＋ GitHub Actions 純 `cookies.txt`＋PO Token 比賽原片下載同步管線（`scripts/unplayed_match_downloader.py`、`scripts/sync_unplayed_videos_to_drive.py`）＋ Meta Muse Secure VM 比賽影片自動下載器（`muse-unplayed-downloader/`）＋ Gemini App 雲端雙技能封裝包（`gemini_skills/` 2 支 ZIP）＋ SQLite（16 資料表 ＋ 2 生涯統計 Views）＋ GitHub Actions（5 Workflows）/ Google Apps Script / Google Colab（4 Notebooks）＋ Vite / Vanilla TypeScript / MWG 1.0 六頁籤戰情看板與 GameDay 靜態複盤網頁

---

## 一、專案總覽與量化統計

本專案針對「台中就是棒社區棒球聯賽 (2024–2026)」台中小海盜隊（U8 / U10 / U12 / U15）建立端到端數據與影音分析平台，核心由五大區塊構成：

1. **核心賽事數據與 YouTube 配對管線（`run_pipeline.py` ＋ `src/` 核心模組）**：自動探索並禮貌爬取 `myscore.games` 網頁、離線解析入庫 SQLite（含同 `boxscore_url` 官網改期去重防呆）、同步兩個 YouTube 頻道並完成賽程配對、執行交叉驗算閘道，匯出純靜態 `pirates.json`。
2. **新賽事自動入列 Google Sheet、Gemini App 雲端技能派工、三通道精華無損合併與上傳閉環（`src/batch_queue_enqueue.py`、`gemini_skills/`、`src/highlights_merge.py`、`src/highlights_sync.py`、`src/highlights_match.py`、`notebooks/colab_highlights_merge.ipynb`、`scripts/gas/trigger_sync_highlights.gs`）**：每日偵測新完賽且具實質逐打席文字紀錄場次，經跨雙分頁聯集去重後追加至 `new_games_queue`（`N001+`）；交由納管於 `gemini_skills/` 的雙技能包（外層調度器 `baseball-pa-batch-dispatcher.zip` ＋ 內層多階段剪輯核心 `baseball-pa-highlight-clipper-gemini-vm.zip`）在 Gemini App VM 內執行零付費 API 剪輯與 16 道硬卡控對帳；再透過三通道複用 `highlights_merge.py` 無損合併多段精華並收攏型態 B 碎段，搭配 P0 碎段防誤傳過濾上傳 YouTube（上限 25 支/輪）、回寫 `Q`/`R` 欄並同步去敏 `pa_clips_manifest.json`。
3. **球員影片片段多軌定位、跑壘歸戶、審核、GameDay 與雲端 GPU 編排（`src/match_events.py`、`src/clips_*.py`、`src/audit_match_clips.py`、`src/export_pbp_review.py`、`scripts/`、`notebooks/`、`.github/workflows/`）**：以純標準庫 Track M（Manifest 快速通道）為優先，支援局部半局對齊與雙段原片自動拆分映射（191/191 已完賽場次 100% 納入 `gemini_manifest`），並完整支援第四種片段分類 `baserunning`（跑壘：同半局前序打席上壘 `player_uid` 追蹤消歧＋錨點鎖定／空窗內插）；保留軌道 A（Scorebug OCR）、軌道 B（`faster-whisper` ASR）、軌道 C（Gemini VLM ＋ OpenCV 微調）完整 GPU 備援；產出審核報告、191 場 MWG 靜態 GameDay 複盤頁與 `player-clips.json`。
4. **跨場個人精華 Player Reel（Phase 5 / Phase 3）、三季跑壘合輯增量打包、雲端剪輯發布 YT 雙通道與 YouTube 章節同步（`config/`、`tools/player_reel/`、`scripts/{build_highlights_index,build_baserunning_compilations,build_player_reel,publish_player_reel,check_privacy_hygiene,sync_yt_chapters}.py`、`.github/workflows/build-player-reel.yml`、`notebooks/colab_player_reel_publish.ipynb`）**：建置位元一致的雙索引與時長側車（`highlights_index.json` ＋ 球季分片 ＋ `segment_durations_manifest.json` ＋ 私有 `private_clip_catalog.json`）；透過 `build_baserunning_compilations.py` 增量打包 2024–2026 三季跑壘精華合輯母片（279 球）並登記於 `config/baserunning_compilations.json` 解決外部原片禁止內嵌（Error 101/150）；透過本機 CLI（支援 `--raw-videos-dir` 裁切跑壘原片）、GitHub Actions（`gdrive_api` 動態重建私有目錄）或 Google Colab（T4/L4 GPU ＋ Drive 備份）一鍵剪輯成片、上傳至 `"Pirates Player Reels"` 播放清單、經真名遮罩淨化登記至 `config/player_reels.yaml` 並通過隱私稽核部署網站。
5. **MWG 1.0 六頁籤靜態戰情看板與本機開發外掛（`web/`）**：無重型框架（Vite ＋ Vanilla TypeScript），純唯讀載入 `pirates.json`、`player-clips.json` 與 `highlights_index.json`（含球季分片）部署於 GitHub Pages；Tab 2「球員影片集合」與 Tab 3「精華影音剪輯」全面升級 5 格 KPI 並納入 `baserunning`（跑壘）篩選，搭配原生 `<dialog>` 跨場連播抽屜、YouTube IFrame FSM 播放器（含跨影片來源 `clip.yt ?? game.yt_id` 無縫連播與 Error 101/150 `EMBED_BLOCKED` 友善提示）及挑片車（本機 DEV／管理員模式顯示雲端發布面板與秒數微調）。

### 檔案數量與規模摘要

| 分類 | 檔案數 | 行數／容量摘要 | Git 版控狀態 |
| :--- | :---: | :--- | :--- |
| 根目錄文件、計畫書、依賴與腳本 | 36 | 8,751 行（795.8 KB；含 `IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md`、`IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md` 等） | 全數已追蹤（`.env` 忽略） |
| Player Reel 設定檔（`config/`） | 4 | 6,398 行（144.5 KB；含 `baserunning_compilations.json`） | 全數已追蹤 |
| Player Reel 核心套件（`tools/player_reel/`） | 13 | 5,377 行（195.5 KB） | 全數已追蹤（含 `framing.py`） |
| Python 後端模組（`src/`） | 24 | 27,056 行（1,087.3 KB / 1.06 MB） | 全數已追蹤 |
| 雲端排程、編排、索引與工具腳本（`scripts/`，含 `scripts/gas/`） | 22 | 20,473 行（825.6 KB；含 `unplayed_match_downloader.py`、`sync_unplayed_videos_to_drive.py`、`build_baserunning_compilations.py`、`state_store.py`） | 全數已追蹤 |
| 自動化測試（`tests/` 32 檔 ＋ `web/src/tests/` 4 檔） | 36 | 24,563 行（Python 19,188L ＋ TypeScript 5,375L） | 全數已追蹤 |
| Notebooks 與操作手冊（`notebooks/` 4 檔 ＋ `docs/` 4 檔） | 8 | 2,298 行（125.5 KB） | 全數已追蹤 |
| Gemini App 技能封裝包（`gemini_skills/`） | 18 | 8,951 行（425.4 KB；含 2 支 ZIP 封裝包與對應解壓目錄） | 全數已追蹤 |
| Meta Muse 比賽影片下載器與輔助工具（`muse-unplayed-downloader/`） | 17 | 5,283 行（226.2 KB；不含忽略之 `work/backup/` 與執行期產物） | 全數已追蹤（`work/backup/`、`downloads/`、`.secure/` 等忽略） |
| CI/CD 工作流程（`.github/workflows/`） | 5 | 1,346 行（55.5 KB） | 全數已追蹤 |
| 前端組態、外掛與靜態 JSON（`web/` 根目錄 6 檔 ＋ `favicon.svg` ＋ `public/data/` 3 檔） | 10 | 組態與外掛 2,630+ 行；含球季分片 `highlights_{2024,2025,2026,meta}.json` | 全數已追蹤（`node_modules/`、`dist/`、`.vite/` 忽略） |
| 前端原始碼（`web/src/`，不含測試） | 32 | 19,583 行（604.3 KB） | 全數已追蹤（含 `core/clipboard-copy.ts`、`core/analytics.ts`、`core/admin-mode.ts`、`components/inline-reel-stage.ts`） |
| 單場靜態 GameDay 複盤頁（`web/public/gameday/`） | 191 | 15.82 MB（191 份 HTML） | 全數已追蹤 |
| 納入版控之資料檔（`data/` 頂層檔） | 14 | `pipeline_state.json` (ADR-01 指標) ＋ `yt_chapter_backfill_state.json` ＋ 其餘 CSV/JSON（`pirates.db` 與 `segment_durations_manifest.json` 卸載至 GitHub Releases） | 依 `.gitignore` 與 ADR-01 納管 |
| 去敏 Manifest 與審核報表目錄（`data/gemini_manifests/`、`data/review_pages/`） | 376 | 183 Manifest ＋ 193 審核 JSON/CSV（731.4 KB） | 全數已追蹤 |
| 歷史版本備份（`backups/clips_v1_pre_voice_first/`） | 7 | 321.6 KB | 全數已追蹤 |
| 專案技能庫（`.agents/skills/`） | 216 | 2.07 MB（4 套技能） | 全數已追蹤 |
| 本地快取與成品輸出（`.gitignore` 忽略） | 1,036 | 約 2,666.4 MB（含 `.cache/player_reel/` 1,444.9 MB、`data/audios_export/` 1,019.5 MB、`outputs/reels/` 17.2 MB） | `.gitignore` 忽略 |

> 目前 Git 儲存庫共追蹤 **1,038** 個檔案；另有 `.gitignore` 忽略之本地快取／實驗／輸出檔案。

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
├── .cache/
│   └── player_reel/                      # [忽略] Player Reel 切片與轉碼原子快取 (118 檔 / 1.41 GB)
├── .github/
│   └── workflows/                        # [版控] GitHub Actions 工作流程 (5 檔)
│       ├── deploy-web.yml                #   建置 web/ 並部署 GitHub Pages
│       ├── update-data.yml               #   每日 09:41 同步賽果、Track M、GameDay 與新場次入列
│       ├── sync-highlights.yml           #   每 3 小時排程＋精華合併上傳、離線雙索引建置與隱私稽核
│       ├── build-player-reel.yml         #   手動觸發雲端剪輯個人精華上傳 YT 並登記清單
│       └── download-unplayed-matches.yml #   每日 10:15/23:30 純 cookies+PO Token 下載未開賽影片至 Drive
├── .venv/                                # [忽略] Python 3.11+ 本地虛擬環境
├── backups/
│   └── clips_v1_pre_voice_first/         # [版控] Voice-First 改版前快照備份 (7 檔)
├── config/                               # [版控] Player Reel 設定與公開遮罩名冊 (4 檔)
│   ├── baserunning_compilations.json     #   2024–2026 跑壘精華合輯母片與單球偏移公開對照表 (279 球)
│   ├── player_reels.yaml                 #   年度個人精華成片登記表（含首支雲端發布 lDwizTkEO2I）
│   ├── reel_presets.yaml                 #   轉播級圖卡配色、Ubuntu/Windows 字型候選與版型預設
│   └── roster_mapping.yaml               #   公開遮罩球員名冊對照（真名覆寫檔 *.local.yaml 已忽略）
├── data/
│   ├── pirates.db                        # [版控] SQLite 核心資料庫 (5.26 MB, 16 表 + 2 Views)
│   ├── 海盜隊網頁標題.csv                  # [版控] myscore.games 聯賽種子清單 (42L)
│   ├── youtube_videos.json               # [版控] YouTube 兩頻道「海盜」影片快取 (4,645L)
│   ├── youtube_match_mapping_report.csv  # [版控] YouTube 比賽與賽程配對報表 (202L)
│   ├── youtube_manual_overrides.csv      # [版控] YouTube 賽程配對人工覆寫表 (3L)
│   ├── highlight_videos.json             # [版控] 賽事精華影片註冊表 (1,546L)
│   ├── highlight_match_mapping_report.csv# [版控] 賽事精華與賽程配對報表 (111L)
│   ├── highlight_manual_overrides.csv    # [版控] 賽事精華人工覆寫表 (1L)
│   ├── player_clip_overrides.csv         # [版控] 球員影片時間戳人工／Gemini 覆寫表 (509L)
│   ├── segment_durations_manifest.json   # [版控] 切片純數值時長側車檔 (2.23 MB，CI 離線位元一致)
│   ├── yt_chapter_backfill_state.json    # [版控] YouTube 逐打席章節同步狀態 (920L / 20.9 KB)
│   ├── private_clip_catalog.json         # [忽略] 含切片定位資訊之私有目錄 (7.36 MB)
│   ├── match_video_pbp_links.csv         # [未追蹤] 本機匯出之比賽影片／文字紀錄對照表 (550L)
│   ├── match_video_pbp_links.json        # [未追蹤] 本機匯出之比賽影片／文字紀錄 JSON (6,494L)
│   ├── gemini_manifests/                 # [版控] 去敏 pa_clips_manifest 快取與索引 (105 檔 / 5.27 MB)
│   ├── review_pages/                     # [版控] 單場審核 JSON 與全庫總表 (193 檔 / 731.4 KB)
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
│   ├── HIGHLIGHTS_AUTO_UPLOAD_SETUP.md   # [版控] Google OAuth、雙 Token 與精華自動上傳設定手冊
│   ├── HIGHLIGHTS_RECLIP_SOP.md          # [新增] 已上傳 YouTube 精華賽事重切與覆蓋 SOP
│   └── phase_5_discovery_notes.md        # [版控] Phase 5 倉庫盤點與未知項核對筆記
├── gemini_skills/                        # [版控] Gemini App 雲端技能封裝包 (2 ZIP / 110.0 KB)
│   ├── baseball-pa-batch-dispatcher.zip  #   外層雙佇列單場隔離調度與狀態回寫技能 (7.5 KB)
│   └── baseball-pa-highlight-clipper-gemini-vm.zip # 內層 Stage 0–3 剪輯與 16 道硬卡控核心技能 (102.5 KB)
├── muse-unplayed-downloader/             # [版控] Meta Muse Secure VM 比賽影片自動下載與輔助剪輯套件 (17 檔 / 226.2 KB)
│   ├── .gitignore                        #   以 work/* + 白名單納管核心代理與測試檔，忽略備份與執行期產物
│   ├── README.md                         #   Meta Muse Secure VM 部署與維運手冊
│   ├── SKILL.md                          #   Meta Muse Agent Skill 定義與執行 SOP
│   ├── requirements.txt                  #   Python 依賴清單（yt-dlp>=2025.1.15）
│   ├── pirates-unplayed-downloader-daily_cron_2330.md # 每日 23:30 台北時間排程與 Drive 同步規格（已去敏）
│   ├── unplayed_match_downloader.py      #   主下載器：Releases DB 同步、三來源探測、雙路線續傳與同場合併
│   ├── clip_inside_park_hr.py            #   逐字稿關鍵字＋播報鏈回溯式場內全壘打剪輯器
│   ├── clip_inside_park_hr.md            #   場內全壘打剪輯器處理邏輯說明（已去敏）
│   ├── make_highlights.py                #   記分板 OCR＋逐字稿＋動作爆發段錨定精華剪輯器
│   ├── make_highlights.md                #   精華自動剪輯器程式邏輯說明
│   ├── downloads/                        #   [忽略] 比賽影片下載輸出與報告目錄
│   └── work/
│       ├── home_chain_proxy.py           #   本機鏈式代理（127.0.0.1:18899 → tunnel → Tailscale → NAS）
│       ├── home-proxy-setup.md           #   Tailscale + Synology DS224+ 家裡網路出口部署指南（已去敏）
│       ├── test_guard.py                 #   360p 格式降級守門測試
│       ├── test_home_proxy.py            #   家裡代理隧道與出口 IP 測試
│       ├── test_homeproxy_route.py       #   單支影片走家裡代理下載路線測試
│       ├── test_resume.py                #   已合併暫存檔直接驗收寫入測試
│       ├── test_resume2.py               #   真實下載中斷與斷點續傳驗證腳本
│       └── backup/                       #   [忽略] 本機歷史版本備份（8 份）
├── notebooks/
│   ├── colab_clips_auto_sync.ipynb       # [版控] 全雲端 Colab GPU + Muse 影片自動同步發布 (13 cells)
│   ├── colab_highlights_merge.ipynb      # [版控] Colab 免費 CPU 多段精華一鍵批次合併 (13 cells)
│   ├── colab_pipeline_runner.ipynb       # [版控] Colab GPU 三軌辨識執行器 (13 cells)
│   └── colab_player_reel_publish.ipynb   # [版控] Colab 個人精華剪輯、上傳 YT 與登記發布 (13 cells)
├── outputs/
│   └── reels/                            # [忽略] Player Reel 個人精華成片與建置報告 (37 檔 / 17.15 MB)
├── scripts/                              # 雲端排程、編排、索引與發布腳本 (22 檔)
│   ├── analyze_colab_realign.py          #   Colab 重辨識前後量化分析報告
│   ├── build_baserunning_compilations.py #   按球季打包跑壘精華合輯母片（支援 --incremental 增量卷冊）
│   ├── build_highlights_index.py         #   雙索引與時長側車建置管線（支援球季分片與跑壘 yt 覆寫）
│   ├── build_player_reel.py              #   跨場個人精華產生器 CLI 入口（含 --raw-videos-dir / --prune-cache）
│   ├── check_privacy_hygiene.py          #   未成年隱私與 Git 追蹤衛生強制稽核
│   ├── cloud_clips_update.py             #   Colab 雲端更新與 Git 推送編排器
│   ├── compare_clip_methods.py           #   離線比較多種片段辨識方法
│   ├── download_match_audios.py          #   本機批次下載比賽純音軌 (.m4a)
│   ├── download_match_videos.py          #   本機批次下載比賽 MP4（含音軌驗證）
│   ├── export_match_links.py             #   匯出比賽連結與 Gemini 提示詞
│   ├── export_yt_cookies.py              #   YouTube Cookies 匯出與驗證工具
│   ├── publish_player_reel.py            #   三棲（本機/Colab/Actions）剪輯發布 YT 與登記引擎
│   ├── realign_all_matches.py            #   本機一鍵全庫三軌重算與審核頁重建
│   ├── setup_google_oauth.py             #   一次性本機 Google OAuth 2.0 授權工具（含 Sheets scope）
│   ├── state_store.py                    #   ADR-01 GitHub Releases 狀態快照 pull/push/verify 工具
│   ├── sync_colab_outputs.py             #   Colab 運算結果安全同步回本機
│   ├── sync_unplayed_videos_to_drive.py  #   GitHub Actions 未開賽影片編排與 Drive 同步引擎
│   ├── sync_yt_chapters.py               #   YouTube 逐打席章節批次同步與配額安全回填
│   ├── unplayed_match_downloader.py      #   雲端獨立版未開賽比賽影片下載器（隔離 muse 目錄）
│   └── gas/
│       ├── README.md                     #   GAS 雙觸發器部署與排錯指南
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
│   ├── highlights_sync.py                #   Drive 上傳、碎段防誤傳、播放清單建立、Manifest 與章節同步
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
├── tests/                                # Python 離線單元與整合測試 (32 檔)
│   ├── test_analyze_colab_realign.py
│   ├── test_asr_half_anchor.py
│   ├── test_audit_match_clips.py
│   ├── test_baserunning_compilations.py  #   跑壘合輯打包、增量卷冊與反 Bot 止損測試
│   ├── test_batch_queue_enqueue.py
│   ├── test_chapters_validator.py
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
│   ├── test_parse_matches.py
│   ├── test_phase3_automation.py
│   ├── test_phase3_scale.py
│   ├── test_player_reel_e2e.py
│   ├── test_player_reel_publish.py       #   雲端發布、播放清單、淨化登記與回退測試
│   ├── test_roster_and_catalog.py
│   ├── test_sync_colab_outputs.py
│   ├── test_sync_unplayed_videos_to_drive.py # GitHub Actions 未開賽下載、Drive 同步與 Workflow 契約測試
│   ├── test_vlm_fallback.py
│   ├── test_youtube_match.py
│   └── test_youtube_sync.py
├── tools/
│   └── player_reel/                      # [版控] Phase 5 / Phase 3 個人精華產生器核心套件 (13 檔)
│       ├── __init__.py
│       ├── assembler.py                  #   雙軌精華影片組裝引擎（含 clip_trims 獨立快取鍵）
│       ├── catalog.py                    #   切片查詢、事件標準化、RBI 與配方檔讀寫
│       ├── chapters.py                   #   YouTube 章節格式化、10s 合併與安全替換
│       ├── framing.py                    #   9:16 投打捕主審智慧構圖定位（OpenCV + NumPy）
│       ├── graphics.py                   #   Pillow 轉播級圖卡渲染（台中小海盜社區棒球隊）
│       ├── logging_utils.py              #   結構化 JSONL 執行紀錄與指標摘要
│       ├── models.py                     #   不可變 clip_id、ClipTrimSpec 與 ReelRecipe v1.1 資料契約
│       ├── probe.py                      #   FFprobe 強化媒體指紋與 faststart 驗證
│       ├── registry.py                   #   公開標題真名遮罩淨化與 player_reels.yaml 冪等登記
│       ├── roster.py                     #   名冊載入、同名消歧與本機隱私真名萃取
│       ├── storage.py                    #   LocalMount / Rclone / GDriveAPI、三層快取失效與微調獨立快取
│       └── transcoder.py                 #   標準化轉碼、--hwaccel、loudnorm、HDR→SDR、9:16 智慧構圖、BGM 混音
├── web/                                  # MWG 1.0 現代靜態前端戰情看板 (Vite + Vanilla TS)
│   ├── index.html                        #   SPA 入口 HTML（含 GA4 gtag.js G-4XB8KK4G0M）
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
│   │   │   ├── pirates.json              #   [版控] 戰情統計靜態 JSON (449.2 KB)
│   │   │   ├── player-clips.json         #   [版控] 球員影片集合靜態 JSON (4.08 MB)
│   │   │   └── highlights_index.json     #   [版控] 跨場精華雙索引公開檔 (805.5 KB)
│   │   └── gameday/                      #   [版控] 191 場 MWG 單場複盤靜態 HTML (15.82 MB)
│   └── src/
│       ├── main.ts                       #   進入點、三資料載入、路由、#share_reel= 解析與 GA4 追蹤
│       ├── types/
│       │   ├── data.ts                   #   pirates / player-clips 資料契約
│       │   └── highlights.ts             #   highlights_index / ReelRecipe / FSM 型別契約
│       ├── core/
│       │   ├── stats.ts                  #   棒球純函式計算引擎
│       │   ├── filters.ts                #   索引、全域篩選與內戰視角聚合
│       │   ├── store.ts                  #   全域狀態與 URL Query 雙向同步
│       │   ├── highlights-store.ts       #   雙索引非同步載入、挑片車與精簡配方序列化
│       │   ├── csv.ts                    #   UTF-8 BOM CSV 下載工具
│       │   ├── analytics.ts              #   GA4 (gtag.js) SPA 頁籤切換 page_view 追蹤模組
│       │   └── clipboard-copy.ts         #   共用 MWG copy-button 剪貼簿複製委派工具
│       ├── components/
│       │   ├── header.ts                 #   標題列、亮暗切換、挑片車計數與 DEV 捷徑
│       │   ├── filter-bar.ts             #   桌面篩選列與手機原生 <dialog> 抽屜
│       │   ├── tabs.ts                   #   WAI-ARIA 六大頁籤切換
│       │   ├── data-table.ts             #   可排序、凍結欄與拖曳欄序數據表
│       │   ├── player-combobox.ts        #   IME 安全球員搜尋選單
│       │   ├── charts.ts                 #   Chart.js 樹搖折線圖封裝
│       │   ├── highlight-drawer.ts       #   原生 <dialog> 跨場連播抽屜（佇列微調＋唯讀分享模式）
│       │   ├── reel-cart.ts              #   挑片車、#share_reel= 分享連結、公開送件 UI 與 DEV 雲端面板
│       │   ├── youtube-player.ts         #   YouTube IFrame FSM 播放器（含邊看邊調列與 101/150 EMBED_BLOCKED 提示）
│       │   └── local-clips-updater.ts    #   [DEV] 本機一鍵影片更新對話框
│       ├── views/
│       │   ├── opponents.ts              #   Tab 1：賽程戰果與對手分析
│       │   ├── player-clips.ts           #   Tab 2：球員影片集合（5 格 KPI／僅跑壘／跑壘連結欄）
│       │   ├── player-reel.ts            #   Tab 3：精華影音剪輯（5 格 KPI／🏃 跑壘 6 子篩選／全壘打與新舊排序）
│       │   ├── player-profile.ts         #   Tab 4：球員跨屆成長檔案
│       │   ├── leaderboards.ts           #   Tab 5：投打排行榜
│       │   └── overview.ts               #   Tab 6：分隊戰情總覽
│       ├── styles/
│       │   ├── tokens.css                #   黑／金／白 Design Tokens 與光暗主題
│       │   ├── reset.css                 #   現代 CSS Reset
│       │   ├── layout.css                #   頁面骨架與容器佈局
│       │   └── components.css            #   共用互動元件樣式 (2,701L)
│       └── tests/
│           ├── stats.test.ts             #   Vitest 算式與 SQLite Views 對齊測試
│           ├── highlights.test.ts        #   Vitest 雙索引、IFrame FSM、挑片車與雲端發布測試
│           ├── local-clips-plugin.test.ts#   本機 Vite 外掛邏輯單元測試
│           └── analytics.test.ts         #   GA4 頁籤切換追蹤與降級防呆單元測試
├── .env                                  # [忽略] 本機環境變數與 API / OAuth 密鑰
├── .gitignore                            # Git 忽略與例外保留規則 (71L)
├── AGENTS.md                             # 專案規範、爬蟲紅線、數據鐵則與驗證閘道
├── ARCHITECTURE.md                       # 系統架構、資料流與 SQLite ER 圖總覽
├── PROJECT_FILES.md                      # 本檔案：專案程式碼與檔案清單
├── README.md                             # 專案導覽與快速上手指南
├── PLAYER_CLIPS_IDENTIFICATION.md        # 球員影片三軌辨識邏輯與參數總覽
├── PLAYER_CLIPS_IMPROVEMENT_SPEC.md      # 影片辨識管線進階優化規格書
├── COLAB_GPU_RUNNER_SPEC.md              # Colab GPU 雲端加速管線規格書
├── REVIEW_PHASE5_FOR_AGY.md              # Phase 5 設計審核意見與裁決紀錄
├── phase_5_v3_1_statcast_player_reel_spec.md # Phase 5 v3.1 Statcast Player Reel 規格書
├── IMPLEMENTATION_PLAN_MWG.md            # MWG 1.0 前端遷移實行計畫
├── IMPLEMENTATION_PLAN_PLAYER_CLIPS.md   # 第五頁籤「球員影片集合」實行計畫
├── IMPLEMENTATION_PLAN_LOCAL_CLIPS_SYNC.md # 本機網頁一鍵「更新影片片段」實行計畫
├── IMPLEMENTATION_PLAN_VLM_FALLBACK.md   # 軌道 C Targeted VLM Fallback 實行計畫
├── IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md # 全雲端更新影片片段與 GameDay 實行計畫 v2
├── IMPLEMENTATION_PLAN_HIGHLIGHTS_AUTO_UPLOAD.md # 賽事精華自動上傳 YouTube 實行計畫
├── IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md # Track M Manifest 免三軌快速通道實行計畫
├── IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md # 新賽事入列 Sheet、Gmail Monitor 派工與無損合併整合實行計畫
├── IMPLEMENTATION_PLAN_PLAYER_REEL.md    # Phase 5 v3.2 / Phase 3 Player Reel 實作計畫
├── IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md # 雲端剪輯上傳 YT 並自動登記個人精華實行計畫
├── IMPLEMENTATION_PLAN_REEL_TRIM_LITE.md # 剪輯車／播放佇列秒數微調計畫（已延伸實作後端配方裁切）
├── IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md # 隊友自助挑選與剪輯精華四方案計畫（方案 1、2 已實作）
├── IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md # 球員頁面／個人精華新增 baserunning（跑壘）分類計畫（已實作）
├── IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md # GitHub Actions 純 cookies+PO Token 未開賽影片下載實作方案
├── reel_recipe_20261224_172345.json      # [未追蹤] 本機測試匯出之 ReelRecipe 範例檔
├── requirements-crawler.txt              # 核心爬蟲與基礎管線依賴
├── requirements-clips.txt                # 影片三軌（OpenCV / Whisper / OCR / GenAI）依賴
├── requirements-highlights.txt           # Google Drive/Sheets/YouTube API、pydantic、PyYAML、Pillow 依賴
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
| `run_pipeline.py` | 169L / 7.3 KB | 已追蹤 | 數據管線總入口（探索 → 下載 → 解析 → YouTube／精華配對 → 驗算 → JSON 匯出） |
| `run_web_dev.bat` | 28L / 803 B | 已追蹤 | Windows 一鍵啟動 `web/` Vite 開發伺服器並自動開啟瀏覽器 |
| `update_all.bat` | 63L / 1.6 KB | 已追蹤 | Windows 一鍵執行 `run_pipeline.py --auto-current`、提交並推送 `main` |
| `update_full_discovery.bat` | 66L / 1.8 KB | 已追蹤 | Windows 一鍵執行 `--discover --refresh-year 2026`、錯誤中止防呆並推送 `main` |
| `run_pipeline_parse_only.bat` | 15L / 499 B | 已追蹤 | Windows 離線重跑快取解析批次檔（使用 `cd /d "%~dp0"`） |
| `requirements-crawler.txt` | 5L / 84 B | 已追蹤 | 爬蟲依賴：`httpx`、`beautifulsoup4`、`lxml`、`tenacity`、`yt-dlp` |
| `requirements-clips.txt` | 13L / 587 B | 已追蹤 | 三軌影片依賴：`yt-dlp`、`opencv-python-headless`、`faster-whisper`、`pypinyin`、`rapidocr-onnxruntime`、`winrt-*`、`google-genai` |
| `requirements-highlights.txt` | 8L / 184 B | 已追蹤 | 精華同步與 Player Reel 依賴：`google-api-python-client`、`google-auth*`、`python-dotenv`、`pydantic>=2.0.0`、`PyYAML>=6.0.0`、`Pillow>=10.0.0` |
| `.gitignore` | 71L / 1.5 KB | 已追蹤 | 忽略快取／私有產物，例外保留公開 JSON、側車檔與分片（`!web/public/data/highlights_meta.json`、`!web/public/data/highlights_*.json`） |
| `skills-lock.json` | 26L / 982 B | 已追蹤 | 外部技能鎖定檔：`gemini-api-cli`、`gemini-api-dev`、`modern-web-guidance` |
| `.env` | 7L / 631 B | 忽略 | 本機環境變數與密鑰 |
| `reel_recipe_20261224_172345.json` | 25L / 0.6 KB | 未追蹤 | 本機測試匯出之 `ReelRecipe` 範例檔 |

#### 專案規範、架構文件與實行計畫書

| 檔案路徑 | 行數 / 大小 | 版控 | 主題說明 |
| :--- | :---: | :---: | :--- |
| `README.md` | 198L / 21.1 KB | 已追蹤 | 專案介紹、六大頁籤與多軌／精華／Player Reel 雲端發布特色、快速上手、驗證閘道與雲端部署說明 |
| `AGENTS.md` | 33L / 3.5 KB | 已追蹤 | 專案開發規範：環境與繁中要求、爬蟲紅線、棒球數據鐵則、MWG 開發規範與強制驗證閘道 |
| `ARCHITECTURE.md` | 751L / 61.0 KB | 已追蹤 | 系統架構、六大子系統 Mermaid 流程圖、三頁雙佇列／雲端發布／IFrame FSM、SQLite ER 圖總覽 |
| `PROJECT_FILES.md` | 751L / 89.5 KB | 已追蹤 | 專案程式碼與檔案清單（本文件） |
| `PLAYER_CLIPS_IDENTIFICATION.md` | 149L / 19.0 KB | 已追蹤 | 球員影片片段三軌辨識邏輯、方法定義與信心度參數總覽 |
| `PLAYER_CLIPS_IMPROVEMENT_SPEC.md` | 163L / 14.6 KB | 已追蹤 | 球員影片辨識管線進階優化規格書 |
| `COLAB_GPU_RUNNER_SPEC.md` | 102L / 8.2 KB | 已追蹤 | Google Colab GPU 雲端加速三軌辨識管線規格書 |
| `REVIEW_PHASE5_FOR_AGY.md` | 411L / 38.6 KB | 已追蹤 | Phase 5 架構與規格審核意見（P0/P1/P2 修訂依據） |
| `phase_5_v3_1_statcast_player_reel_spec.md` | 422L / 26.4 KB | 已追蹤 | Phase 5 v3.1 私有版 Statcast Player Reel 原始規格書 |
| `IMPLEMENTATION_PLAN_MWG.md` | 379L / 19.4 KB | 已追蹤 | MWG 1.0 現代靜態前端遷移實行計畫 |
| `IMPLEMENTATION_PLAN_PLAYER_CLIPS.md` | 274L / 22.1 KB | 已追蹤 | 第五頁籤「球員影片集合」實行計畫 |
| `IMPLEMENTATION_PLAN_LOCAL_CLIPS_SYNC.md` | 75L / 5.8 KB | 已追蹤 | 本機網頁一鍵「更新影片片段」實行計畫 |
| `IMPLEMENTATION_PLAN_VLM_FALLBACK.md` | 145L / 22.1 KB | 已追蹤 | 軌道 C Targeted VLM Fallback ＋ OpenCV ±2s 微調實行計畫 |
| `IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md` | 102L / 10.9 KB | 已追蹤 | 全雲端「更新影片片段與 GameDay 網頁」實行計畫 v2 |
| `IMPLEMENTATION_PLAN_HIGHLIGHTS_AUTO_UPLOAD.md` | 218L / 20.1 KB | 已追蹤 | 賽事精華影片自動上傳 YouTube 並回寫戰情看板實行計畫 |
| `IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md` | 487L / 60.9 KB | 已追蹤 | Track M「Manifest 免三軌快速通道」實行計畫（定稿 v2.1） |
| `IMPLEMENTATION_PLAN_GEMINI_HIGHLIGHTS_AUTOMATION.md` | 524L / 59.7 KB | 已追蹤 | 新賽事自動入列 Google Sheet、Gmail Monitor 派工與多段精華無損合併整合實行計畫（v2.2） |
| `IMPLEMENTATION_PLAN_PLAYER_REEL.md` | 489L / 51.6 KB | 已追蹤 | Phase 5（v3.2）跨場個人精華、獨立分頁、攻守投全收錄與 Phase 3 規模化擴展實作計畫 |
| `IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md` | 245L / 26.7 KB | 已追蹤 | 雲端剪輯上傳 YT 雙通道（GitHub Actions ＋ Colab）並自動登記個人精華清單實行計畫 |
| `IMPLEMENTATION_PLAN_REEL_TRIM_LITE.md` | 170L / 11.0 KB | 已追蹤 | 剪輯車／播放佇列秒數微調實作計畫（`1bd40da` 已實作並延伸支援 `ReelRecipe v1.1` 後端 `clip_trims` 裁切） |
| `IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md` | 264L / 29.3 KB | 已追蹤 | 隊友自助挑選與剪輯精華四方案實作計畫（`bbf2f2f` 完成方案 1 連播分享連結、`33d0311` 完成方案 2 公開模式送件 UI） |
| `IMPLEMENTATION_PLAN_BASERUNNING_CLIPS.md` | 223L / 20.2 KB | 已追蹤 | 球員頁面／個人精華新增 `baserunning`（跑壘）第四分類計畫（`7c21af4` 已依預設決策實作並延伸落地三季跑壘合輯增量打包管線） |
| `IMPLEMENTATION_PLAN_GHA_UNPLAYED_DOWNLOADER.md` | 490L / 30.8 KB | 已追蹤 | GitHub Actions ＋ `YT_COOKIES_BASE64` ＋ `bgutil-ytdlp-pot-provider` 純雲端未開賽影片下載實作方案（v1.2，M1–M3 雲端實跑驗收通過，進入 M4 觀察期） |

---

### 3.2 Python 後端核心數據管線（`src/`，8 支）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心函式 / 類別 |
| :--- | :---: | :--- | :--- |
| `src/__init__.py` | 1L / 49 B | `src` Python 套件標記檔 | — |
| `src/seed_loader.py` | 134L / 3.9 KB | 讀取並解析 `data/海盜隊網頁標題.csv`，萃取年度、賽季、盃賽類型、年齡層與分組 | `extract_league_meta`, `classify_team_group`, `load_seeds` |
| `src/discovery.py` | 234L / 9.1 KB | 連線探索 `myscore.games` 新屆賽事連結，增量維護種子 CSV | `clean_link_text`, `extract_links_from_html`, `fetch_page`, `extract_titles_from_html`, `get_existing_urls`, `discover_pirate_links` |
| `src/fetch.py` | 231L / 8.3 KB | 禮貌網頁爬蟲，單線程循序、`>= 1.5s` 間隔、容錯熔斷並快取至 `data/raw_html/` | `fetch_url`, `fetch_and_cache`, `fetch_all`, `main` |
| `src/parse.py` | 992L / 33.8 KB | 離線解析 HTML 快取，以 `player_uid` 歸戶、轉換整數 `outs`，並支援同 `boxscore_url` 官網改期去重原地更新 | `parse_coaches`, `parse_roster`, `parse_matches`, `resolve_player`, `parse_batting_stats`, `parse_pitching_stats`, `parse_top10_sb`, `upsert_team_matches`, `parse_and_store_team`, `parse_all`, `main` |
| `src/db.py` | 437L / 19.7 KB | 初始化 SQLite Schema（`PRAGMA foreign_keys = ON`），定義 16 資料表與 2 生涯統計 Views；`player_video_clips` CHECK 支援 4 類（含 `'baserunning'`）並提供冪等原子遷移 | `get_db_connection`, `ensure_player_video_clips_schema`, `init_db` |
| `src/verify.py` | 519L / 23.0 KB | 自動化交叉驗算閘道（外鍵、同名隔離、出局數、0 局責失、內戰視角、排除教練拋打） | `VerificationRunner`, `main` |
| `src/export_json.py` | 419L / 15.6 KB | 以唯讀連線讀取 `data/pirates.db`，預判 `pirate_side` 並匯出 `web/public/data/pirates.json` | `get_readonly_connection`, `resolve_pirate_side`, `build_dataset`, `export_json`, `main` |

---

### 3.3 YouTube 影片、新賽事入列、賽事精華與多軌球員影片引擎（`src/`，16 支）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心函式 / 類別 |
| :--- | :---: | :--- | :--- |
| `src/youtube_sync.py` | 1,149L / 44.4 KB | 掃描兩 YouTube 頻道「海盜」比賽影片至 `data/youtube_videos.json`；內建抗 Bot 多層備援 | `normalize_text`, `contains_pirates`, `extract_part_label`, `is_obvious_non_match_title`, `classify_match_video`, `sync_youtube_videos`, `main` 等 |
| `src/youtube_match.py` | 947L / 35.5 KB | YouTube 影片與 `matches` 多維度評分對齊，支援人工覆寫表與補傳完整版自動替換 | `MatchEvent`, `parse_video_title`, `score_video_against_event`, `match_and_store_videos`, `main` 等 |
| `src/batch_queue_enqueue.py` | 1,008L / 36.8 KB | 偵測新完賽文字紀錄場次，跨雙分頁聯集去重後追加至 `new_games_queue`（`N001+`） | `sanitize_game_name`, `detect_enqueue_candidates`, `format_queue_row`, `append_queue_rows`, `sync_new_matches_to_sheet`, `main` 等 |
| `src/highlights_merge.py` | 1,336L / 52.4 KB | 多段賽事精華影片無損合併引擎（本機／Colab `--stage-local-dir` ＋ Drive API v3 雙模式） | `is_segment_video_filename`, `resolve_segment_order`, `run_ffmpeg_concat`, `verify_merged_output`, `merge_highlights`, `main` 等 |
| `src/highlights_sync.py` | 1,887L / 75.3 KB | Drive／本機精華上傳 YouTube（碎段防誤傳、`--auto-merge`、上限 25、雙 Token、回寫 `Q`/`R` 欄、去敏 Manifest、章節狀態更新與**新增共用 `ensure_youtube_playlist()`**） | `QuotaExceededError`, `build_google_credentials`, `build_drive_and_youtube_services`, `sync_gemini_manifests`, `upload_video_to_youtube`, `ensure_youtube_playlist`, `add_video_to_playlist`, `build_sheets_service` 等（22 符號） |
| `src/highlights_match.py` | 1,093L / 41.8 KB | 純離線解析精華檔名、三層賽程配對、自動組裝 YouTube 標題與說明；重建前清空 `match_highlights` 並自動清除 `highlight_videos` 舊／已忽略孤兒列 | `load_highlights_cache`, `parse_highlight_filename`, `resolve_highlight_event`, `build_highlight_youtube_metadata`, `match_and_store_highlights`, `main` 等 |
| `src/match_events.py` | 1,406L / 57.5 KB | 下載與解析官網單場 `show_record.php` / `show_text.php`，萃取全員攻守與獨立跑壘事件（同半局前序打席上壘 `player_uid` 追蹤消歧，排除連帶得分與教練拋打） | `STANDALONE_BASERUNNING_KEYWORDS`, `is_standalone_baserunning_event`, `summarize_baserunning_result`, `extract_all_players_involvement`, `fetch_and_parse_matches`, `main` 等 |
| `src/clips_manifest.py` | 1,576L / 67.5 KB | **Track M（純標準庫免三軌快速通道）**：白名單去敏、跨片拼合與雙段原片自動拆分映射、局部半局對齊（191/191 已完賽 100% 覆蓋）、跑壘錨點與空窗內插（`MANIFEST_BASERUNNING_PRE_ROLL_SEC = 5`）、同名消歧與漏錄保護 | `_build_concat_segments_if_applicable`, `_map_sec_to_segment`, `sanitize_manifest_payload`, `align_pa_sequence_with_batters`, `align_game_from_manifests` 等 |
| `src/clips_scorebug.py` | 1,847L / 76.4 KB | **軌道 A（視覺狀態機）**：RapidOCR / WinRT OCR 掃描記分板、3 幀多數決清洗與 B-S 歸零定位（同步相容跑壘分類） | `ScorebugOCR`, `scan_video_scorebug`, `clean_scorebug_timeline`, `align_game_all_players`, `ensure_scorebug_scans` 等 |
| `src/clips_asr.py` | 3,417L / 138.1 KB | **軌道 B-0 & B（語音精修）**：`faster-whisper` 逐字稿轉錄、靜音幻覺過濾、半局重建與三通道 DP 精修 | `build_player_matcher`, `infer_half_segments_from_transcript`, `refine_clips_with_asr` 等 |
| `src/clips_vlm_fallback.py` | 1,743L / 72.4 KB | **軌道 C（Targeted VLM Fallback）**：盲區 3×3 九宮格交由 Gemini VLM 判讀並搭配 OpenCV ±2s 微調 | `detect_blind_windows`, `build_contact_sheets`, `call_vlm_on_sheets`, `refine_event_sec_with_opencv`, `refine_clips_with_vlm_fallback` 等 |
| `src/clips_pipeline.py` | 1,794L / 81.1 KB | 四模式（`--manifest-mode only/auto/off`）整合管線、寫庫前冪等遷移 Schema、同步內插 `baserunning` 片段、加權 LIS 單調性防呆與覆寫套用 | `apply_manual_overrides`, `store_player_clips_to_db`, `run_clips_pipeline`, `main` 等 |
| `src/import_gemini_manifest.py` | 1,030L / 40.4 KB | 歷史 `pa_clips_manifest.json` 批次校準匯入工具（「只修偏差、不退化」，支援 `baserunning` 校準評估） | `evaluate_manifest_file`, `merge_overrides_csv`, `apply_updates_to_db`, `run_import`, `main` 等 |
| `src/audit_match_clips.py` | 1,148L / 52.9 KB | 單場與全庫時間軸品質審核引擎（支援 `gemini_manifest` 豁免規則） | `AuditFinding`, `MatchAuditReport`, `audit_match_timeline`, `audit_match`, `main` 等 |
| `src/export_pbp_review.py` | 2,202L / 80.3 KB | 離線複刻 `show_text.php` 產出 MWG 1.0 單場 GameDay 靜態網頁與精華膠囊 | `build_gameday_stem`, `render_pbp_review_html`, `generate_pbp_review`, `generate_all_pbp_reviews`, `sync_gameday_highlights`, `main` |
| `src/export_clips_json.py` | 360L / 14.8 KB | 從 SQLite 匯出 `web/public/data/player-clips.json`（新增 `baserunning_clips`、`total_baserunning` 與冪等正規化） | `fmt_mmss`, `build_clips_dataset`, `export_clips_json`, `main` |

---

### 3.4 Player Reel 設定檔與核心產生器套件（`config/` 4 檔 ＋ `tools/player_reel/` 13 檔）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心函式 / 類別 |
| :--- | :---: | :--- | :--- |
| `config/baserunning_compilations.json` | 3,659L / 98.0 KB | 純公開零個資之跑壘精華合輯母片註冊表（2024 `_c96ROFsYBc` 21 球、2025 `e0C4LvxGjFg` 122 球、2026 `xMDWhhHdGBA` 136 球，共 279 球與合輯偏移秒數） | JSON 註冊表 |
| `config/player_reels.yaml` | 10L / 0.4 KB | 年度個人精華成片登記表（含首支雲端發布登記 `高〇展_2015-10` → `lDwizTkEO2I`） | YAML 組態 |
| `config/reel_presets.yaml` | 42L / 1.2 KB | 轉播級圖卡配色、Windows ＋ Ubuntu/Debian Noto CJK 字型候選路徑與 16:9 / 9:16 版型預設 | YAML 組態 |
| `config/roster_mapping.yaml` | 2,687L / 44.9 KB | 全庫 268 位球員公開遮罩名冊對照（`*.local.yaml` 真名檔受 `.gitignore` 隔離） | YAML 名冊 |
| `tools/player_reel/__init__.py` | 6L / 0.2 KB | Player Reel 核心套件標記檔 | — |
| `tools/player_reel/models.py` | 378L / 12.7 KB | 不可變 `clip_id` 契約（含 `_defense_F{1..9}` 與 `_EV..._baserunning`）、`ClipRole`（4 類含 `baserunning`）、`SegmentKind`（含 `raw_video_slice`）、`ClipTrimSpec`、`ReelRecipe v1.1`、`BuildReport` | `is_coach_pitch_player`, `normalize_defense_pos_code`, `make_clip_id`, `ClipTrimSpec`, `ReelRecipe`, `BuildReport` 等 |
| `tools/player_reel/roster.py` | 347L / 13.6 KB | 球隊名冊載入、同名消歧、排除教練拋打與本機隱私真名萃取 | `PlayerNotFoundError`, `AmbiguousPlayerError`, `RosterPlayer`, `generate_roster_from_db`, `extract_local_real_names`, `RosterRegistry`, `main` |
| `tools/player_reel/catalog.py` | 455L / 14.7 KB | 私有切片目錄查詢、8 種跑壘事件碼分類與權重（`SB`/`CS`/`PO_OUT`/`EARLY_LEAVE`/`BR_OUT`/`WP_PB`/`ERR_ADV`/`BR_OTHER`）、RBI 解析、標籤與影響力評分及配方檔讀寫 | `normalize_event_type`, `parse_rbi`, `derive_tags`, `compute_impact_score`, `query_clips`, `load_private_catalog`, `load_recipe`, `save_recipe` |
| `tools/player_reel/storage.py` | 1,315L / 48.5 KB | 儲存後端抽離（`LocalMount` / `Rclone` / `GDriveAPI` 雙回退）、三層快取自動失效判定、5 型態裁切（含 `raw_video_slice` 原片裁切與無原片優雅跳過）、`_trim_cache_tag` 獨立微調快取、`_clamp_trimmed_range` 邊界夾限警示與 `--prune-cache` LRU 清理 | `ClipStorageBackend`, `LocalMountBackend`, `RcloneBackend`, `GDriveAPIBackend`, `_trim_cache_tag`, `_clamp_trimmed_range`, `fetch_clip_to_cache`, `fetch_clips_parallel` |
| `tools/player_reel/framing.py` | 181L / 6.6 KB | 9:16 投打捕主審智慧構圖定位模組（離線 OpenCV ＋ NumPy 動態能量與本壘後方機位約束） | `FramingResult`, `detect_baseball_framing` |
| `tools/player_reel/probe.py` | 313L / 12.4 KB | FFprobe 強化媒體指紋（`tbn`/`sar`/視音等長/`start_time`）與 MP4 `faststart` 快速驗證 | `resolve_binary`, `probe_media`, `is_fast_concat_compatible`, `has_faststart`, `read_mp4_duration_fast` |
| `tools/player_reel/transcoder.py` | 629L / 20.7 KB | 標準化轉碼、Phase 3 `--hwaccel` 探測與失敗回退 `libx264`、2-pass `loudnorm`、HDR→SDR、9:16 智慧構圖與 BGM 混音 | `clear_hw_encoder_cache`, `probe_hw_encoder`, `measure_loudness`, `normalize_clip`, `render_card_video`, `mix_bgm` |
| `tools/player_reel/graphics.py` | 472L / 16.9 KB | Pillow 轉播級圖卡渲染（支援 `player`/`mixed` 片頭卡、純中文 `【跑壘】` 與防截斷下標條及片尾卡；預設隊名「台中小海盜社區棒球隊」） | `load_presets`, `load_cjk_font`, `aspect_size`, `compute_graphics_hash`, `render_intro_card`, `render_lower_third`, `render_outro_card` |
| `tools/player_reel/assembler.py` | 600L / 23.9 KB | 雙軌個人精華組裝引擎（`fast` / `showcase`）、盜壘統計摘要、`clip_trims` 獨立轉碼快取鍵、原子輸出與最終 `ffprobe` 驗收 | `_compute_norm_cache_key`, `assemble_reel` |
| `tools/player_reel/registry.py` | 386L / 14.9 KB | **公開個人精華登記引擎**：標題真名遮罩與禁用路徑淨化、說明欄章節嵌入、`yt_id` 冪等去重置頂與 `scope="mixed"` 參與球員自動展開 | `sanitize_public_reel_title`, `derive_reel_season`, `build_reel_youtube_description`, `register_player_reel` |
| `tools/player_reel/chapters.py` | 213L / 7.9 KB | 共用 YouTube 章節格式化、10 秒合併防呆、`<>` 清洗、`>=1h` 格式、外部手動時間戳偵測與非破壞式區塊替換 | `sanitize_chapter_text`, `format_timestamp`, `build_chapters`, `has_external_manual_timestamps`, `upsert_chapter_block`, `sanitize_chapter_text_multiline`, `parse_iso8601_duration`, `format_clip_chapter_label`, `compute_chapter_content_hash` |
| `tools/player_reel/logging_utils.py` | 80L / 2.7 KB | 結構化 JSONL 執行紀錄與效能指標摘要工具 | `new_run_id`, `RunLogger`, `format_metrics_summary` |

---

### 3.5 雲端排程、編排、索引與發布腳本（`scripts/` 22 檔、`notebooks/` 4 檔、`docs/` 4 檔）

| 檔案路徑 | 行數 / 大小 | 職責說明與核心符號 |
| :--- | :---: | :--- |
| `scripts/build_baserunning_compilations.py` | 1,222L / 44.4 KB | **三季跑壘精華合輯母片打包管線**：優先自本機原片目錄或 `yt-dlp --download-sections`（遇反 Bot 即停標記 `needs_cookies`）裁切標準化 720p30（前後 ±2s 緩衝）、`ffmpeg -c copy` 無損合併（漂移 `< 1.0s`）、`unlisted` 上傳頻道並更新 `config/baserunning_compilations.json`；支援 `--incremental` 增量卷冊模式不重傳舊母片 |
| `scripts/build_highlights_index.py` | 2,438L / 106.4 KB | 雙索引與時長側車建置管線：產出 `segment_durations_manifest.json`、公開 `highlights_index.json`（含球季分片、per-clip `yt` 跑壘合輯／原片覆寫與 `uploaded/<folder>.mp4` 總長誤差 `> 2.0s` 自動重探防漂移）與私有 `private_clip_catalog.json` |
| `scripts/build_player_reel.py` | 398L / 17.1 KB | 跨場個人精華產生器 CLI 入口（支援 `--role baserunning`、`--raw-videos-dir`、配方檔 `clip_trims` 預覽表格與警示輸出、`fast`/`showcase`、`--hwaccel`、`--display-name local` 與 `--prune-cache`） |
| `scripts/publish_player_reel.py` | 586L / 24.8 KB | **三棲（本機/Colab/Actions）一鍵發布引擎**：支援 `--recipe`/`--recipe-json`/`--recipe-b64`、透傳 `recipe.clip_trims` 並輸出 `trim_warnings`、動態重建私有目錄、剪輯、上傳 YT（`unlisted`＋章節）、`ensure_youtube_playlist("Pirates Player Reels")`、登記 `player_reels.yaml` 與重建公開索引；含 `load_recipe_from_inputs`, `publish_player_reel`, `build_parser`, `main` |
| `scripts/check_privacy_hygiene.py` | 327L / 12.5 KB | 未成年球員隱私與 Git 追蹤衛生強制稽核腳本（`git ls-files` 黑名單 ＋ 公開產物含 `baserunning_compilations.json` 反向真名掃描） |
| `scripts/state_store.py` | 2,123L / 85.8 KB | ADR-01 GitHub Releases 狀態快照工具（`pull`/`push`/`verify` 管理 `pirates.db` 與 `segment_durations_manifest.json` 指標檔 `data/pipeline_state.json`） |
| `scripts/sync_yt_chapters.py` | 498L / 20.5 KB | YouTube 逐打席章節批次同步與配額安全回填（50 筆/次 `videos.list`、片長校驗、`quotaExceeded` 即停） |
| `scripts/cloud_clips_update.py` | 2,436L / 105.3 KB | Colab 全雲端編排腳本（Git 拉取、Drive 快取軟連結、Muse 影片池、三軌執行、GameDay 重繪、WAL 收斂與白名單推送） |
| `scripts/setup_google_oauth.py` | 286L / 11.9 KB | 一次性本機 Google OAuth 2.0 授權與驗證工具（`--mode drive` 最小 `DRIVE_SCOPES` 含 `drive`＋`spreadsheets`；`--mode youtube` 品牌帳戶 Token） |
| `scripts/gas/trigger_update_data.gs` | 206L / 7.5 KB | GAS 每日定時呼叫 GitHub `update-data.yml` `workflow_dispatch` API 腳本 |
| `scripts/gas/trigger_sync_highlights.gs` | 586L / 21.3 KB | GAS 雙分頁聯掃事件觸發器（`SYNC_HL_` 命名隔離支援併入 `Code.gs`；預檢 `uploaded/` 並呼叫 `sync-highlights.yml`） |
| `scripts/gas/README.md` | 109L / 8.4 KB | GAS 雙觸發器部署與排錯指南 |
| `scripts/download_match_videos.py` | 728L / 27.3 KB | 本機批次下載比賽 YouTube MP4（強制含視訊與音軌驗證） |
| `scripts/download_match_audios.py` | 755L / 29.6 KB | 本機批次下載比賽純音軌（`.m4a` ＋ `ffprobe` 驗收） |
| `scripts/export_yt_cookies.py` | 238L / 8.7 KB | YouTube Cookies 本機匯出與格式驗證輔助工具 |
| `scripts/realign_all_matches.py` | 392L / 15.4 KB | 本機一鍵全庫三軌時間軸重算、審核頁重建與 Drive 同步工具 |
| `scripts/sync_colab_outputs.py` | 723L / 25.0 KB | Colab 運算結果（JSON、快取、`pirates.db` 自動備份）安全同步回本機工具 |
| `scripts/sync_unplayed_videos_to_drive.py` | 815L / 29.9 KB | **GitHub Actions 未開賽影片編排與 Google Drive 同步引擎**：複用 `src/highlights_sync.py` 憑證、遠端 `.mp4` 防重、拉回／回存 `_state/` 快取、呼叫 `scripts/unplayed_match_downloader.py`、16 MB Resumable Upload 上傳新片／覆蓋大小異動之合併檔（略過分段）、上傳後即刪本機 `.mp4`、寫出 `$GITHUB_STEP_SUMMARY` 與格式降級／認證告警 JSON（`_FORMAT_DEGRADED_KEYWORDS` 涵蓋 `360p 合併格式`、`Requested format is not available`、`Only images are available`） |
| `scripts/unplayed_match_downloader.py` | 3,780L / 148.9 KB | **雲端獨立版未開賽比賽影片下載器**（隔離 `muse-unplayed-downloader/`）：支援 `--existing-video-ids-file` 遠端防重、`--pot-server-url` 透傳 `bgutil-ytdlp-pot-provider`、`--pending-path`／`--staging-dir` 工作隔離、`--max-new-downloads` 配額防截斷合併組、`--min-free-gb` 磁碟止損、同場多影片自動合併、`_extract_ytdlp_error_tail()`（優先取 `stderr` `ERROR:` 行避開 `stdout` 尾行 `null`）、擴充 `_is_format_degraded_error()`（涵蓋 360p／`Requested format is not available`／`Only images are available`）、格式探測失敗／降級 `[diag]` 診斷日誌與告警分類摘要（`auth_or_bot_failures`／`format_degraded_failures`） |
| `scripts/analyze_colab_realign.py` | 828L / 32.9 KB | Colab 重辨識前後（Before vs After）量化分析與差異報表 |
| `scripts/compare_clip_methods.py` | 540L / 24.7 KB | 完全離線比較單一球員片段多種辨識方法之評估工具 |
| `scripts/export_match_links.py` | 404L / 14.8 KB | 從 SQLite 匯出各場次 YouTube 連結、文字紀錄連結與 Gemini 任務提示詞 |
| `notebooks/colab_clips_auto_sync.ipynb` | 496L / 27.1 KB | Colab 全雲端「更新影片片段與 GameDay 網頁」一鍵發布 Notebook（13 cells） |
| `notebooks/colab_highlights_merge.ipynb` | 338L / 14.5 KB | Colab 免費標準 CPU 一鍵批次無損合併 Notebook（13 cells，`--stage-local-dir` 避開 FUSE） |
| `notebooks/colab_pipeline_runner.ipynb` | 466L / 26.1 KB | Colab GPU 三軌辨識加速執行 Notebook（13 cells，RapidOCR + CUDA） |
| `notebooks/colab_player_reel_publish.ipynb` | 388L / 18.7 KB | Colab 個人精華剪輯發布 Notebook（13 cells：掛載 Drive、SSD 快取、T4/L4 GPU `--hwaccel auto`、上傳 YT 與自動登記） |
| `docs/HIGHLIGHTS_AUTO_UPLOAD_SETUP.md` | 121L / 6.4 KB | 賽事精華自動上傳 YouTube 設定手冊（OAuth 同意畫面發布、雙 Token、Secrets 與常見問題排除） |
| `docs/GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md` | 160L / 10.2 KB | 三頁雙佇列總覽、Sheets API 啟用、重跑 OAuth 授權、`gemini_skills/` 對應與 `batch_queue_enqueue.py` 維運指南 |
| `docs/HIGHLIGHTS_RECLIP_SOP.md` | 271L / 17.2 KB | 已上傳 YouTube 精華賽事透過 Gemini App Skill 整場重切與覆蓋標準作業程序（5 大防踩雷鐵則、5 階段步驟與 ADR-01 快照同步） |
| `docs/phase_5_discovery_notes.md` | 47L / 3.9 KB | Phase 5 開發前倉庫實測盤點與未知項核對筆記 |

#### 3.5.1 Gemini App 雲端技能封裝包（`gemini_skills/`，2 檔 / 全數已追蹤）

供上傳至 Gemini App 執行「零付費外部 API、僅消耗 Google AI Pro 訂閱額度」雲端自動剪輯工作流程之版本控制封裝包（由 `3299cb0` 納入版控）：

| 封裝檔案 | 大小 / 內容規模 | 版控 | 角色與關鍵內容 |
| :--- | :---: | :---: | :--- |
| `gemini_skills/baseball-pa-batch-dispatcher.zip` | 7.5 KB（7,659 B）｜1 份 `SKILL.md`（141L / 18.8 KB） | 已追蹤 | **外層雙佇列單場調度技能**：監聽 `[BASEBALL_PA_JOB]`／`[BASEBALL_PA_NEW]`／`[BPA_GXXX]`／`[BPA_NXXX]` Gmail Monitor 郵件或單場領單；強制單次 Task 僅處理 1 場、固定單一主模型、單回合最多 1 條 VM 指令、Google Drive 冪等防重工、`/tmp` 隔離與磁碟清理、逾時殘留 `ffmpeg` 檢查、回寫精準分頁狀態並維護 `CONFIG!CONSECUTIVE_FAILS` 熔斷計數 |
| `gemini_skills/baseball-pa-highlight-clipper-gemini-vm.zip` | 102.5 KB（104,935 B）｜2 份 `.md` ＋ 13 支 `.py`（共 5,680L） | 已追蹤 | **內層多階段 VM 剪輯核心技能**：實作 Stage 0（代理／雙模態預篩／半局優先分段）→ Stage 1（波次隔離 Subagent 與純視覺兩段式追蹤）→ Stage 1.5（跨段驗證與 3 格總覽圖）→ Stage 1.6（官方 `show_text.php` 對帳與 16 道硬卡控）→ Stage 2A/2B（硬卡控 1080p 高畫質渲染與 0.25x 慢動作抽取）→ Stage 3（Google Drive 歸檔與大檔無損分段備援） |

> **`baseball-pa-highlight-clipper-gemini-vm.zip` 內含模組明細**：
> - 文件：`SKILL.md`（217L / 49.3 KB）、`baseball_pa_highlight_clipper_architecture.md`（286L / 28.0 KB）
> - 腳本（`scripts/`，13 支）：`config.py`（693L）、`download_drive_source.py`（110L）、`download_hq_source.py`（89L）、`parse_myscore_pbp.py`（237L）、`stage0_prepare_and_proxy.py`（1,030L）、`stage0_vm_proxy.py`（125L）、`stage1_visual_zoom_and_frames.py`（340L）、`stage15_validate_and_contact_sheet.py`（542L）、`stage16_official_reconcile.py`（1,174L）、`stage2a_render_1080p60.py`（53L）、`stage2a_render_highlights.py`（404L）、`stage2b_slowmo_mechanics.py`（55L）、`stage3_lossless_segment.py`（325L）

#### 3.5.2 Meta Muse 比賽影片下載與輔助剪輯套件（`muse-unplayed-downloader/`，17 檔 / 全數已追蹤）

部署於 Meta Muse Secure VM 的獨立（Standalone）比賽影片每日自動下載套件，並隨附家裡網路出口鏈式代理、驗證測試腳本與兩支實驗剪輯工具；納入版控前已完成目錄攤平與去敏（球員姓名遮罩為「〇」、個人 Tailscale IP／Drive 資料夾 ID／Muse `chat_id` 與 `device_id` 改為環境變數或佔位符）。

| 檔案路徑 | 行數 / 大小 | 職責說明與關鍵特性 |
| :--- | :---: | :--- |
| `muse-unplayed-downloader/.gitignore` | 12L / 0.2 KB | 採 `work/*` ＋ `!work/...` 反向白名單納管鏈式代理、設定指南與 5 支測試腳本；忽略 `work/backup/`（本機保留 8 份歷史備份）、`downloads/`、`.secure/`、`.venv/`、`*.log` 與 `cookies*.txt` |
| `muse-unplayed-downloader/unplayed_match_downloader.py` | 3,483L / 136.2 KB | **主下載器**：讀取 `data/pipeline_state.json` 自 GitHub Releases `data-latest` 同步並驗證 gzip／解壓後 SHA-256 DB；匯整三來源目標（DB 3 小時前未開賽場次 ＋ 即時 YouTube 探測 `work/live_yt_cache.json` ＋ 近 2 天頻道新片掃描與 14 天 `channel_scan_pending.json`）；雙下載路線（家裡網路出口 `--home-proxy` 優先，失敗自動切直連＋cookies 備援，共用可續傳 `work/staging/` 與 360p 降級守門）；同場多影片依 `sort_order` 自動 `ffmpeg` 合併（標記 `merged_from`）；`ffprobe` 雙軌驗收並產出 `download_manifest.json` 與 UTF-8-SIG `unplayed_matches_report.csv` |
| `muse-unplayed-downloader/pirates-unplayed-downloader-daily_cron_2330.md` | 36L / 7.6 KB | 每日 23:30 台北時間（對應家裡 Synology NAS 23:00–02:00 電源排程）Muse Cron 執行與 Google Drive `pirates_baseball/videos` 同步規格（已去敏，Drive ID／NAS IP／Muse ID 改為佔位符） |
| `muse-unplayed-downloader/README.md` | 157L / 8.9 KB | Meta Muse Secure VM 部署、手動執行、排程與 Cookies 安全設定維運手冊 |
| `muse-unplayed-downloader/SKILL.md` | 65L / 3.6 KB | Meta Muse Agent Skill 定義（`pirates-unplayed-match-downloader`）與執行 SOP |
| `muse-unplayed-downloader/requirements.txt` | 1L / 18 B | 最小 Python 依賴清單（`yt-dlp>=2025.1.15`） |
| `muse-unplayed-downloader/clip_inside_park_hr.py` | 241L / 10.3 KB | 逐字稿關鍵字（含 ASR 誤聽變體）＋播報鏈回溯式場內全壘打自動剪輯器，產出獨立片段、驗證幀與報告 JSON |
| `muse-unplayed-downloader/clip_inside_park_hr.md` | 93L / 5.3 KB | 場內全壘打剪輯器處理流程、防坑說明與實測結果文件（未成年球員姓名已遮罩） |
| `muse-unplayed-downloader/make_highlights.py` | 587L / 25.9 KB | 記分板 OCR 狀態機＋逐字稿＋本壘區動作爆發段錨定之「每打席最後一個 play」精華自動剪輯器 |
| `muse-unplayed-downloader/make_highlights.md` | 156L / 9.8 KB | 精華自動剪輯器 5 步邏輯、狀態一致性修正與調校限制說明 |
| `muse-unplayed-downloader/work/home_chain_proxy.py` | 115L / 3.5 KB | 家裡網路出口本機鏈式代理（`127.0.0.1:18899` → Muse tunnel proxy `3130` → Tailscale → NAS `proxy.py:8899`），透過 `MUSE_NAS_PROXY_HOST` / `MUSE_NAS_PROXY_PORT` 讀取位址與埠號 |
| `muse-unplayed-downloader/work/home-proxy-setup.md` | 101L / 6.3 KB | Tailscale ＋ Synology DS224+（Container Manager `proxy.py`）家裡網路出口部署指南（VM Tailscale IP 已去敏） |
| `muse-unplayed-downloader/work/test_guard.py` | 50L / 2.2 KB | 360p 格式降級守門單元與即時測試腳本 |
| `muse-unplayed-downloader/work/test_home_proxy.py` | 40L / 1.4 KB | tunnel → NAS 代理隧道與出口 IP 連通性測試腳本（讀取 `MUSE_NAS_PROXY_HOST` / `MUSE_NAS_PROXY_PORT`） |
| `muse-unplayed-downloader/work/test_homeproxy_route.py` | 14L / 0.4 KB | 單支影片經本機鏈式代理下載路線驗證腳本 |
| `muse-unplayed-downloader/work/test_resume.py` | 39L / 1.5 KB | 已合併暫存檔免重抓直接驗收寫入測試腳本 |
| `muse-unplayed-downloader/work/test_resume2.py` | 93L / 3.0 KB | 真實下載中斷後保留 `.part` 並從斷點續傳驗證腳本 |

---

### 3.6 前端戰情看板與本機開發外掛（`web/`）

#### 3.6.1 組態、外掛與靜態資源

| 檔案路徑 | 行數 / 大小 | 職責說明與重點設定 |
| :--- | :---: | :--- |
| `web/index.html` | 36L / 1.5 KB | SPA 單頁入口 HTML（`lang="zh-Hant"`、響應式 viewport、亮暗防閃爍腳本、GA4 `gtag.js` `G-4XB8KK4G0M` 含 `async` 與 `fetchpriority="low"`、掛載 `#app`） |
| `web/package.json` | 23L / 462 B | 依賴與腳本（`chart.js`、`vite`、`vitest`、`typescript`） |
| `web/package-lock.json` | 1,694L / 52.8 KB | npm 相依樹鎖定檔 |
| `web/tsconfig.json` | 18L / 452 B | TypeScript 編譯設定（ES2022、`bundler` 解析、嚴格型別檢查） |
| `web/vite.config.ts` | 15L / 341 B | Vite ＋ Vitest 組態（`base: "./"` 相容 GitHub Pages 子路徑部署） |
| `web/vite-plugin-local-clips.ts` | 871L / 30.6 KB | 本機開發模式專屬外掛（`apply: "serve"`、限 `127.0.0.1` / `::1`；相容跑壘分類正規化） |
| `web/public/favicon.svg` | 6L / 499 B | 網站向量圖示 |
| `web/public/data/pirates.json` | — / 449.2 KB | 靜態戰情數據與 SQLite Views 基準值（由 `export_json.py` 生成） |
| `web/public/data/player-clips.json` | — / 4.08 MB | 靜態球員影片片段集合（由 `export_clips_json.py` 生成） |
| `web/public/data/highlights_index.json` | — / 805.5 KB | 跨場影音雙索引公開檔（攻守投全角色＋年度個人精華成片，由 `build_highlights_index.py` 生成） |
| `web/public/gameday/*.html` | 191 檔 / 15.82 MB | 單場 MWG 逐打席複刻網頁與精華膠囊連結（檔名主鍵 `{league_id}_{site_match_id}_{team_id}.html`） |

#### 3.6.2 應用程式入口、型別與核心計算引擎（`web/src/`）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心匯出 |
| :--- | :---: | :--- | :--- |
| `web/src/main.ts` | 530L / 17.3 KB | 進入點：載入三大靜態資料、組裝六大視圖／抽屜／挑片車、監聽 `#share_reel=` 與 `hashchange` 自動開啟唯讀連播佇列、DEV 本機更新窗，並以 `lastTrackedTab` 去重觸發 GA4 頁籤切換 `page_view` | — |
| `web/src/types/data.ts` | 454L / 10.6 KB | `pirates.json` / `player-clips.json` 全域資料契約（`ClipType` 支援 `baserunning`，含 `baserunning_clips`、`total_baserunning`） | `COACH_PITCH_UID`, `TabId`, `ClipType`, `ClipAlignMethod` 等 |
| `web/src/types/highlights.ts` | 268L / 6.6 KB | 跨場個人精華雙索引（`baserunning` 角色、per-clip `yt?`、5 種跑壘子篩選）、`EMBED_BLOCKED` FSM 狀態、`ClipTrimSpec`、`SharedReelPayloadV1` 與 `ReelRecipe v1.1` 型別契約 | `HighlightClipRole`, `PlayerHighlightFilterPreset`, `PlayerFsmState`, `SharedReelPayloadV1`, `ReelRecipeV11` 等 |
| `web/src/core/stats.ts` | 149L / 3.9 KB | 棒球純函式計算引擎（AVG / OBP / SLG / OPS / ERA / WHIP / K7 / 整數出局數與 0 局防呆） | `calcAvg`, `calcEra`, `calcWhip`, `calcK7`, `formatInnings` 等 |
| `web/src/core/filters.ts` | 1,035L / 28.6 KB | 索引建立、全域多維度篩選、海盜內戰勝負視角計算與聚合引擎 | `createDatasetIndex`, `computeOverview`, `computeBattingLeaderboard`, `computePitchingLeaderboard`, `computeOpponents`, `getPlayerHistory` 等 |
| `web/src/core/store.ts` | 303L / 8.6 KB | 全域狀態管理器與 URL Query 雙向同步（含 `reel` 分頁；預設選中球員 `黃〇越_2016-11`） | `createDefaultFilters`, `parseStateFromSearch`, `serializeStateToSearch`, `AppStore` 等 |
| `web/src/core/highlights-store.ts` | 2,193L / 72.5 KB | 非同步載入 `highlights_index.json`（含球季分片與優雅降級）、`resolveClipPlayback()` 取 `clip.yt ?? game.yt_id` 跨源連播、`BASERUNNING_EVENT_ZH` 與 5 種跑壘子篩選、跨來源依局數排序、版本化 `localStorage` 挑片車與微調、`#share_reel=` Base64URL 編解碼及隊友送件文字 | `BASERUNNING_EVENT_ZH`, `resolveClipPlayback`, `encodeSharedReelHash`, `decodeSharedReelHash`, `formatTeammateSubmissionText`, `clampClipTrim`, `HighlightsStore` 等 |
| `web/src/core/csv.ts` | 53L / 1.6 KB | 瀏覽器端 UTF-8 BOM（`\uFEFF`）CSV 產生與下載工具 | `escapeCsvCell`, `buildCsvContent`, `downloadCsv` |
| `web/src/core/analytics.ts` | 59L / 1.8 KB | GA4（`G-4XB8KK4G0M`）SPA 頁籤切換虛擬 `page_view` 追蹤模組；無 `gtag` 環境安全略過 | `GA_MEASUREMENT_ID`, `GtagFunction`, `LocationSnapshot`, `buildTabPageTitle`, `trackTabPageView` |
| `web/src/core/clipboard-copy.ts` | 138L / 4.4 KB | 共用 MWG `copy-button` 剪貼簿複製工具（Invoker Commands `CommandEvent` 委派＋`click` 回退＋`legacyCopy`＋VoiceOver 去重 live region） | `copyTextFromTarget`, `copyRawTextSilently`, `bindCopyButtonContainer` |

#### 3.6.3 共用 UI 元件、六大視圖與樣式系統（`web/src/`）

| 檔案路徑 | 行數 / 大小 | 職責說明 | 核心匯出 |
| :--- | :---: | :--- | :--- |
| `web/src/components/header.ts` | 356L / 11.9 KB | 頂部標題列、台北時區更新時間、兩態亮暗切換、挑片車入口計數徽章與行動版篩選徽章 | `createHeader`, `formatTaipeiTimestamp` 等 |
| `web/src/components/filter-bar.ts` | 390L / 12.4 KB | 桌面篩選列與手機原生 `<dialog closedby="any">` 抽屜篩選器 | `createFilterBar`, `countActiveFilterGroups` 等 |
| `web/src/components/tabs.ts` | 175L / 5.2 KB | 遵循 MWG / WAI-ARIA Tabs 鍵盤規範之**六大主頁籤**切換元件 | `MAIN_TABS`, `createTabs` 等 |
| `web/src/components/data-table.ts` | 1,364L / 44.1 KB | 可排序、橫向捲動、首欄凍結並支援拖曳自訂欄位順序之通用數據表 | `createDataTable`, `resolveColumnOrder`, `reorderColumnKeys` 等 |
| `web/src/components/player-combobox.ts` | 312L / 9.0 KB | IME 安全無障礙球員搜尋選單（嚴格綁定 `player_uid`） | `createPlayerCombobox`, `formatPlayerOptionLabel` 等 |
| `web/src/components/charts.ts` | 225L / 5.8 KB | Chart.js 精簡樹搖封裝元件（響應主題 Tokens 之折線圖） | `createTrendChart` 等 |
| `web/src/components/highlight-drawer.ts` | 770L / 27.7 KB | 原生 `<dialog closedby="any">` 跨場連播側邊抽屜（佇列原生 `<details>` 秒數微調、`OpenQueueOptions` 唯讀分享模式橫幅＋「＋ 複製到我的剪輯車」且不污染訪客 `localStorage`、微調清單複製與透傳 `enableCloudPublish`） | `DrawerTabId`, `OpenQueueOptions`, `createHighlightDrawer` 等 |
| `web/src/components/reel-cart.ts` | 887L / 33.7 KB | 網頁挑片車、`#share_reel=` 複製連播分享連結、公開模式隊友 3 步驟送件卡（隱藏 Python CLI、提供複製配方傳給管理員與下載配方檔）、`ReelRecipe v1.1`（含 `clip_trims`）與**本機 DEV 限定「☁️ 雲端剪輯上傳 YT」內嵌面板** | `ReelCartOptions`, `ReelCartController`, `createReelCart` |
| `web/src/components/youtube-player.ts` | 1,711L / 56.3 KB | YouTube IFrame 跨場連播 FSM 引擎（`isEmbedBlockedError` 處理 101/150 `EMBED_BLOCKED` 狀態與記憶、`resolvePlayback`、`replayCurrentClip`、`getCurrentTime`、`setTrimControlsHidden`、250ms 守衛、`.yt-trim-bar` 邊看邊調快調列） | `isEmbedBlockedError`, `HighlightPlayerEngine`, `YoutubePlayerPanelOptions`, `YoutubePlayerPanelController`, `createYoutubePlayerPanel` 等 |
| `web/src/components/local-clips-updater.ts` | 451L / 14.7 KB | 本機開發模式專屬原生 `<dialog>` 互動視窗（正式建置 Tree-Shake 移除） | `createLocalClipsUpdater` 等 |
| `web/src/views/opponents.ts` | 505L / 15.6 KB | Tab 1：賽程戰果與對手分析（含 Gameday／原片／精華連結與連播抽屜觸發） | `createOpponentsView` 等 |
| `web/src/views/player-clips.ts` | 853L / 29.9 KB | Tab 2：球員影片集合（依 `player_uid` 檢視打擊／投球／守備／**跑壘**連結、5 格 KPI、「僅跑壘」篩選與 CSV 匯出並聯動連播抽屜） | `createPlayerClipsView` 等 |
| `web/src/views/player-reel.ts` | 856L / 30.6 KB | **Tab 3：精華影音剪輯**（獨立分頁：5 張 KPI 卡、`🏃 跑壘` 角色與 6 子篩選、打擊「全壘打」、`新到舊／舊到新` 排序與批次加入挑片車） | `PlayerReelViewOptions`, `PlayerReelViewController`, `createPlayerReelView` |
| `web/src/views/player-profile.ts` | 525L / 20.5 KB | Tab 4：球員跨屆成長檔案（分享連結、趨勢雙折線圖與個人精華入口聯動） | `createPlayerProfileView` 等 |
| `web/src/views/leaderboards.ts` | 623L / 21.0 KB | Tab 5：投打排行榜（跨季／單季切換、Min PA/IP 滑桿、排除教練拋打、CSV 匯出） | `createLeaderboardsView` 等 |
| `web/src/views/overview.ts` | 219L / 5.5 KB | Tab 6：分隊戰情總覽（5 張 KPI 卡片 ＋ 各隊戰績表） | `createOverviewView` 等 |
| `web/src/styles/tokens.css` | 252L / 10.0 KB | 黑／金／白主題 Design Tokens 與光暗模式變數（含青藍色系 `--color-baserunning-*`） | CSS Custom Properties |
| `web/src/styles/reset.css` | 113L / 1.8 KB | 輕量現代 CSS Reset | — |
| `web/src/styles/layout.css` | 170L / 3.1 KB | 頁面骨架、容器寬度與響應式格線 | — |
| `web/src/styles/components.css` | 2,701L / 57.1 KB | 互動元件樣式（含 `.clip-pill--baserunning`、`.reel-role-badge--baserunning`、`.shared-reel-banner`、`.reel-teammate-guide`、`.queue-trim-*`、`.yt-trim-bar`、`.trim-badge`、`.reel-sort-group`、`.reel-cloud-panel`） | — |

---

### 3.7 自動化測試（`tests/` 32 檔 ＋ `web/src/tests/` 4 檔）

| 檔案路徑 | 行數 / 大小 | 涵蓋驗證內容 |
| :--- | :---: | :--- |
| `tests/test_analyze_colab_realign.py` | 271L / 12.3 KB | Colab 重辨識前後轉移矩陣、單調性稽核與 Cookies 驗證遮罩 |
| `tests/test_asr_half_anchor.py` | 687L / 37.3 KB | 軌道 B-0 ASR 語音半局重建與靜音幻覺過濾 |
| `tests/test_audit_match_clips.py` | 629L / 29.7 KB | 全場審核引擎、海盜內戰 Gameday 唯一檔名、精華膠囊渲染與 DB 拆隊回退 |
| `tests/test_baserunning_compilations.py` | 295L / 10.7 KB | 跑壘合輯打包管線：三季分組、偏移計算、`--incremental` 增量卷冊模式與反 Bot 止損測試 |
| `tests/test_batch_queue_enqueue.py` | 570L / 22.8 KB | 6 項入列篩選、跨雙分頁聯集去重、`N001+`/`G171+` 雙前綴、`CONFIG` 狀態保護與 OAuth Scopes |
| `tests/test_chapters_validator.py` | 400L / 15.1 KB | YouTube 章節 10 秒防呆合併、`>=1h` 格式、`<>` 清洗、手動時間戳防撞、50 筆批次讀取與 `quotaExceeded` 中止 |
| `tests/test_clips_manifest.py` | 1,914L / 90.1 KB | Track M 白名單去敏、跨片拼合與雙段原片拆分映射、局部半局對齊、跑壘錨點與內插、同名消歧、晚開播豁免與漏錄保護 |
| `tests/test_clips_p1.py` | 912L / 49.6 KB | P1 雙軌對齊演算法、Scorebug 時間軸與事件匹配 |
| `tests/test_cloud_clips_update.py` | 833L / 34.9 KB | 全雲端編排器軟連結、密鑰遮罩、併發衝突中止、Muse 影片池與 Manifest 模式 |
| `tests/test_colab_gpu_runner.py` | 611L / 30.5 KB | Colab GPU 雲端加速與雙環境相容性 |
| `tests/test_download_match_audios.py` | 250L / 11.2 KB | 本機批次下載比賽純音軌（`.m4a` ＋ `ffprobe` 驗收） |
| `tests/test_download_match_videos.py` | 362L / 16.8 KB | 本機批次下載比賽 MP4（強制含音軌驗證） |
| `tests/test_export_match_links.py` | 285L / 10.3 KB | `scripts/export_match_links.py` 場次歸併、狀態分類與提示詞格式 |
| `tests/test_fetch.py` | 174L / 7.2 KB | 禮貌爬蟲容錯、備援與熔斷機制 |
| `tests/test_highlights_match.py` | 423L / 21.1 KB | 賽事精華檔名解析、三層配對、標題組裝、`highlight_videos` 舊／已忽略孤兒列清理與 SQLite/JSON 閉環 |
| `tests/test_highlights_merge.py` | 567L / 24.4 KB | 多段精華合併引擎：三種分段命名、三層排序、缺段攔截、型態 B 收攏與 `--stage-local-dir` 清理 |
| `tests/test_highlights_sync.py` | 1,158L / 52.5 KB | Drive + YouTube 精華自動上傳、碎段防誤傳、雙分頁回寫、章節狀態更新與 Manifest 同步 |
| `tests/test_import_gemini_manifest.py` | 600L / 27.0 KB | 歷史 Gemini Manifest DP 對齊、防退化、覆寫冪等性與輕量環境匯入 |
| `tests/test_match_events.py` | 496L / 31.7 KB | 單場文字紀錄解析、獨立跑壘事件辨識、同隊同名上壘追蹤消歧與半成品快取偵測 |
| `tests/test_parse_matches.py` | 335L / 12.4 KB | `parse.py` 同 `boxscore_url` 官網改期去重原地更新、保留影片關聯與內戰隊伍隔離 |
| `tests/test_phase3_automation.py` | 181L / 8.3 KB | Phase 3 `sync-highlights.yml` 契約、`trigger_sync_highlights.gs` 語法與選配分片檔存在性／空提交防護 |
| `tests/test_phase3_scale.py` | 515L / 20.1 KB | Phase 3 `--hwaccel` 探測與回退 `libx264`、`GDriveAPIBackend`、`--prune-cache` LRU 清理與球季分片（含 `baserunning` 計數） |
| `tests/test_player_reel_e2e.py` | 832L / 32.4 KB | Player Reel FFmpeg 動態合成夾具之離線 E2E 測試（含 9:16 智慧構圖、三層快取失效與 `clip_trims` 裁切／邊界警示） |
| `tests/test_player_reel_publish.py` | 740L / 29.1 KB | 雲端發布全 Mock 閉環：`TestRegistry`、`TestEnsureYoutubePlaylist`、`TestGDriveAPIBackendFallbacks`、`TestPublishPlayerReelCLI` |
| `tests/test_roster_and_catalog.py` | 1,056L / 50.5 KB | 名冊消歧、`clip_id` 確定性、無碰撞守位、攻守投跑歸戶、per-clip `yt` 覆寫、片長重探防漂移、雙層體積閘道與隱私稽核 |
| `tests/test_sync_colab_outputs.py` | 430L / 17.8 KB | Colab 輸出白名單同步、備份命名防撞與損毀檔案攔截 |
| `tests/test_sync_unplayed_videos_to_drive.py` | 557L / 20.2 KB | GitHub Actions 未開賽下載 M1–M3 離線測試：遠端清單防重、PO Token 透傳、`yt-dlp` `stderr` `ERROR:` 擷取、格式降級分類（`360p`／`Requested format`／`Only images`）、合併組略過與覆蓋、分段嚴格略過、機密遮罩告警與 Workflow YAML 契約 |
| `tests/test_vlm_fallback.py` | 1,322L / 64.0 KB | 軌道 C Targeted VLM Fallback、五道寫回閘門與 Scorebug 防呆 |
| `tests/test_youtube_match.py` | 102L / 4.1 KB | YouTube 賽程配對與補傳完整版替換 |
| `tests/test_youtube_sync.py` | 337L / 15.1 KB | YouTube 同步解析器與抗 Bot 多層備援鏈 |
| `web/src/tests/stats.test.ts` | 822L / 31.1 KB | Vitest 棒球算式、篩選聚合、欄位拖曳、`baserunning_clips` 與 SQLite Views 基準值完全對齊測試 |
| `web/src/tests/highlights.test.ts` | 4,067L / 156.1 KB | Vitest `highlights_index.json`（含跑壘 per-clip `yt` 與 5 子篩選）、IFrame FSM（含 `EMBED_BLOCKED` 101/150）、挑片車、秒數微調、`#share_reel=` 編解碼與唯讀隔離、隊友公開模式送件文字／UI（方案 1＋2）、管理員模式與 DEV 雲端發布面板測試 |
| `web/src/tests/local-clips-plugin.test.ts` | 126L / 4.5 KB | Vite 本機影片更新外掛參數驗證、JSON 正規化與 Git 暫存白名單測試 |
| `web/src/tests/analytics.test.ts` | 51L / 1.7 KB | GA4 頁籤標題組合、缺 `gtag` 安全降級與 `page_view` 參數傳遞單元測試 |

---

### 3.8 CI/CD 工作流程（`.github/workflows/`，5 檔）

| 檔案路徑 | 行數 / 大小 | 觸發條件與動作 |
| :--- | :---: | :--- |
| `.github/workflows/update-data.yml` | 273L / 11.2 KB | 每日 UTC 01:41（台灣 09:41）排程或手動觸發；同步 Manifest → `run_pipeline.py` → Track M ＋ GameDay ＋ `verify.py` → 條件式入列 `new_games_queue` → 提交 `[skip ci]` 並呼叫 `deploy-web.yml` |
| `.github/workflows/sync-highlights.yml` | 409L / 17.0 KB | **每 3 小時排程（`17 */3 * * *`）** ＋ GAS／手動觸發；安裝 `ffmpeg` 執行無損合併、上傳、雙分頁回寫 `Q`/`R` 欄、Track M、GameDay 同步、離線重建 `highlights_index.json` ＋ `check_privacy_hygiene.py`（含選配分片檔存在性與空提交防護） |
| `.github/workflows/build-player-reel.yml` | 219L / 9.2 KB | 手動 `workflow_dispatch`（貼上精簡 `recipe_json`）；安裝 `ffmpeg`＋`fonts-noto-cjk`、`publish_player_reel.py` 動態重建私有目錄並串流抓片剪輯、上傳 YT（預設 `unlisted`）＋ `"Pirates Player Reels"`、登記 `config/player_reels.yaml`、隱私稽核後提交 `[skip ci]` 並呼叫 `deploy-web.yml` |
| `.github/workflows/download-unplayed-matches.yml` | 231L / 8.9 KB | 每日台灣時間 `10:15`（UTC `02:15`）與 `23:30`（UTC `15:30`）排程＋手動觸發；採獨立 `concurrency`（`unplayed-video-downloader`）與最小權限（`contents: read`, `issues: write`），使用 **Node.js 22**、`requirements-crawler.txt`＋`requirements-highlights.txt`＋**`yt-dlp[default]`**，拉取 Releases DB → 啟動 `bgutil-ytdlp-pot-provider` Docker 服務 → 解碼 `YT_COOKIES_BASE64` → 執行 `scripts/sync_unplayed_videos_to_drive.py` → `if: always()` 條件式開啟／更新 `yt-cookies-alert` Issue（自動建立標籤）→ `if: always()` 輸出 `bgutil-provider` 容器尾段日誌並清理暫存與容器 |
| `.github/workflows/deploy-web.yml` | 77L / 1.7 KB | `web/**` 異動推送、手動或由上述工作流程 `workflow_call`；執行 `typecheck`、`test`、`build` 並部署至 GitHub Pages |

---

### 3.9 資料檔、產出目錄、備份與本地快取

#### 3.9.1 `data/` 頂層資料檔與版控子目錄

| 路徑 | 數量 / 大小 | 版控 | 職責說明 |
| :--- | :---: | :---: | :--- |
| `data/pirates.db` | 5.26 MB | 已追蹤 | SQLite 核心資料庫（16 資料表 ＋ 2 生涯統計 Views） |
| `data/海盜隊網頁標題.csv` | 42L / 8.5 KB | 已追蹤 | `myscore.games` 歷屆種子網址清單（UTF-8-SIG） |
| `data/youtube_videos.json` | 4,645L / 176.7 KB | 已追蹤 | YouTube 兩頻道含「海盜」影片中繼資料快取 |
| `data/youtube_match_mapping_report.csv` | 202L / 79.8 KB | 已追蹤 | YouTube 原片與賽程配對信心評分報表 |
| `data/youtube_manual_overrides.csv` | 3L / 255 B | 已追蹤 | YouTube 賽程配對人工覆寫表 |
| `data/highlight_videos.json` | 1,546L / 80.4 KB | 已追蹤 | 已上傳賽事精華影片註冊表 |
| `data/highlight_match_mapping_report.csv` | 111L / 51.3 KB | 已追蹤 | 賽事精華與賽程配對報表 |
| `data/highlight_manual_overrides.csv` | 1L / 44 B | 已追蹤 | 賽事精華人工覆寫範本 |
| `data/player_clip_overrides.csv` | 509L / 62.9 KB | 已追蹤 | 球員影片片段最高優先級人工／Gemini 校準覆寫表 |
| `data/segment_durations_manifest.json` | 2.23 MB | 已追蹤 | 切片純相對檔名與數值時長側車檔（供 CI 離線重建 `highlights_index.json` 位元一致） |
| `data/yt_chapter_backfill_state.json` | 920L / 20.9 KB | 已追蹤 | YouTube 逐打席章節回填狀態與雜湊紀錄（單一寫入責任） |
| `data/private_clip_catalog.json` | 7.36 MB | 忽略 | 含 4 型態切片真實定位資訊之私有目錄（`.gitignore` 保護） |
| `data/match_video_pbp_links.csv` | 550L / 145.8 KB | 未追蹤 | `export_match_links.py` 本機匯出之比賽對照 CSV |
| `data/match_video_pbp_links.json` | 6,494L / 310.8 KB | 未追蹤 | `export_match_links.py` 本機匯出之比賽對照 JSON |
| `data/gemini_manifests/` | 105 檔 / 5.27 MB | 已追蹤 | 去敏後 `pa_clips_manifest` JSON 快取與 `manifest_index.json` |
| `data/review_pages/` | 193 檔 / 731.4 KB | 已追蹤 | 單場審核 `*_audit.json` ＋ `all_matches_audit_summary.{json,csv}` |

#### 3.9.2 `.gitignore` 忽略之本地快取、實驗產物與個人精華輸出

| 目錄 | 檔案數 / 占用容量 | 說明 |
| :--- | :---: | :--- |
| `.cache/player_reel/` | 118 檔 / 1,444.85 MB | Player Reel 切片與轉碼原子快取（可用 `scripts/build_player_reel.py --prune-cache` 清理） |
| `outputs/reels/` | 37 檔 / 17.15 MB | Player Reel 個人精華成片、未配對名單與 JSONL 執行紀錄 |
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

> 各子系統詳細決策樹、三頁雙佇列與 YouTube IFrame FSM 狀態機、Player Reel M0–M4 與雲端發布登記閉環、六頁籤前端分層與 SQLite 16 資料表 ER 圖，請參閱 [ARCHITECTURE.md](ARCHITECTURE.md)。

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

    subgraph Sub2["雙佇列入列、無損合併與精華同步"]
        DB --> ENQ["batch_queue_enqueue.py"]
        ENQ --> SHEET["Google Sheet 三頁雙佇列 (N001+)"]
        SHEET <--> GEM["跨專案 Code.gs + Gmail Monitor + gemini_skills/*.zip"]
        GEM --> DRV["Google Drive highlights/"]
        DRV --> MRG["highlights_merge.py (三通道)"]
        MRG --> HLS["highlights_sync + match"]
        HLS --> DB
        HLS --> MAN["data/gemini_manifests/ (183)"]
    end

    subgraph Sub3["多軌影片定位、跑壘歸戶與 GameDay"]
        DB --> ME["match_events.py (+baserunning)"]
        MAN --> TM["Track M: clips_manifest.py (雙段/局部半局/跑壘)"]
        ME --> TM
        ME --> ABC["Track A/B/C: scorebug + asr + vlm"]
        TM --> PIPE["clips_pipeline.py + overrides"]
        ABC --> PIPE
        PIPE --> DB
        DB --> GDAY["export_pbp_review.py (191)"]
        DB --> EXP_CLIPS["export_clips_json.py (+baserunning)"]
    end

    subgraph Sub4["Player Reel、三季跑壘合輯 & 雲端發布 YT"]
        CFG["config/*.yaml + baserunning_compilations.json"] --> BIDX["build_highlights_index.py"]
        DB --> BIDX
        MAN --> BIDX
        BRC["build_baserunning_compilations.py (--incremental)"] --> CFG
        BIDX --> HYG["check_privacy_hygiene.py"]
        HYG --> HIDX["public/data/highlights_index.json (+ 分片)"]
        BIDX --> PRIV["private_clip_catalog.json"]
        PRIV --> BRC
        PRIV --> PUB["publish_player_reel.py + tools/player_reel/ (含 registry)"]
        PUB -->|"上傳 YT + Pirates Player Reels"| CFG
        PRIV --> CHAP["sync_yt_chapters.py"]
    end

    subgraph Sub5["雲端與本機編排"]
        CLOUD["5 Workflows / 雙 GAS / 4 Colab / Vite 外掛"] -.-> Sub1
        CLOUD -.-> Sub2
        CLOUD -.-> Sub3
        CLOUD -.-> Sub4
        MUSE["Meta Muse 比賽下載器\n(muse-unplayed-downloader/)"]
        GHA_DL["GitHub Actions 未開賽下載\n(cookies + PO Token)"]
        ISS["GitHub Issue\n(yt-cookies-alert)"]
        DB -.->|"Releases data-latest"| MUSE
        YT -.->|"家裡出口/直連備援"| MUSE
        MUSE -->|"原片與報告"| GDV["Google Drive\npirates_baseball/videos"]
        DB -.->|"Releases data-latest"| GHA_DL
        YT -.->|"直連 + cookies + PO Token"| GHA_DL
        GHA_DL -->|"新片/覆蓋合併檔/報告"| GDV
        GHA_DL -.->|"認證/格式降級告警"| ISS
    end

    subgraph Sub6["MWG 1.0 六頁籤靜態前端 (web/)"]
        EXP_JSON --> PJ["public/data/pirates.json"]
        EXP_CLIPS --> CJ["public/data/player-clips.json"]
        HIDX --> WEB["main + core (analytics / clipboard-copy) + FSM(101/150) + 6 views (4 角色含跑壘)"]
        PJ --> WEB
        CJ --> WEB
        WEB -.->|"gtag.js / page_view"| GA4["Google Analytics 4 (G-4XB8KK4G0M)"]
        GDAY --> GD_HTML["public/gameday/*.html (191)"]
    end
```

---

## 五、專案維護備註（盤點觀察）

1. **工作區未追蹤檔案盤點**：目前僅餘 3 個未納入 Git 版控且未被 `.gitignore` 忽略的檔案：`data/match_video_pbp_links.csv`、`data/match_video_pbp_links.json`、`reel_recipe_20261224_172345.json`。
2. **本機大型快取空間提醒**：`.cache/player_reel/`（118 檔 / 約 1.41 GB）與 `data/audios_export/`（13 檔 / 約 1.00 GB）皆已正確由 `.gitignore` 排除；前者可透過 `.venv\Scripts\python.exe scripts/build_player_reel.py --prune-cache` 依 LRU 安全清理。
