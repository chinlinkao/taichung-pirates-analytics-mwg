# GitHub Actions ＋ `YT_COOKIES_BASE64` ＋ `bgutil-ytdlp-pot-provider` 未開賽比賽影片下載實作方案

> **更新日期**：2026-12-29  
> **版本狀態**：v1.2（已完成 M1–M3 實作並通過雲端實跑驗收 Run `#52548112657`，進入 M4 7–14 天觀察期；程式獨立置於主專案 `scripts/`，完全不更動 `muse-unplayed-downloader/`）  
> **適用環境**：GitHub Actions（`ubuntu-latest`）＋ Docker（`brainicism/bgutil-ytdlp-pot-provider`）＋ Python 3.12 ＋ `yt-dlp[default]` ＋ `ffmpeg`/`ffprobe` ＋ Node.js 22 ＋ Google Drive API v3（複用專案既有 OAuth 憑證）  
> **核心目標**：在**不依賴 Meta Muse Secure VM、不連 Tailscale 與家裡 NAS 代理**的前提下，透過 GitHub Actions 純雲端排程自動下載「未開賽」與「官方頻道新片」原片並同步至 Google Drive `pirates_baseball/videos`，內建 PO Token 抗 360p 降級、遠端 Drive 防重複下載、磁碟空間保護與 Cookie 失效自動告警機制。

---

## 一、設計背景與核心挑戰解法

原 Meta Muse Secure VM 方案（`muse-unplayed-downloader/`）依賴兩項環境專屬條件：一是以 `home_chain_proxy.py` 穿透 Muse tunnel 連回家裡 Synology NAS `proxy.py`（受限於 23:00–02:00 開機窗與約 300 KB/s 頻寬）；二是以 Muse 內建 `hatch_gws_cli` 上傳 Google Drive。改用純 `cookies.txt` 直連 GitHub Actions 後，單支 700 MB 影片下載可縮短至數分鐘且不受 NAS 開機時間限制，但必須正面解決以下 5 項雲端機房挑戰：

| 編號 | 關鍵挑戰 | 實作解法 |
| :---: | :--- | :--- |
| 1 | **機房 IP 即使帶合法 `cookies.txt`，仍常被 YouTube 降級成 `format 18`（360p）**，觸發程式既有的格式降級守門 | 在 Runner 啟動 Docker 容器 `brainicism/bgutil-ytdlp-pot-provider:latest`（監聽 `127.0.0.1:4416`）並安裝 `bgutil-ytdlp-pot-provider` `yt-dlp` 插件，搭配 `--js-runtimes node --remote-components ejs:github` 自動附帶 PO Token。 |
| 2 | **GitHub Actions 每次皆為乾淨 Runner**，本地無歷史 `.mp4`、無 `live_yt_cache.json` 與 `channel_scan_pending.json` | 執行下載前由外層編排腳本查詢 Google Drive `GDRIVE_VIDEOS_FOLDER_ID` 既有影片清單，產生 `--existing-video-ids-file` 交由主程式遠端防重；同時於 Drive（或 Actions Cache）跨次持久化 `live_yt_cache.json` 與 `channel_scan_pending.json`。 |
| 3 | **取代 Muse 專屬 `hatch_gws_cli`** | 複用專案既有 `src/highlights_sync.py` 的 `build_google_credentials()` 與 `build_drive_and_youtube_services()`，以 Google Drive API v3（16 MB Resumable Upload）上傳新片／合併檔，並覆蓋更新 `download_manifest.json` 與 `unplayed_matches_report.csv`。 |
| 4 | **`ubuntu-latest` 磁碟約 14 GB**，週末連戰多支 700 MB–1.5 GB 影片同時暫存易爆碟 | 預設單輪上限 `--max-downloads 6`（透傳 `--limit`），每支上傳並驗收通過後即刪除本地暫存／成品檔，且每次下載前檢核可用空間（`< 2 GB` 優雅止損）。 |
| 5 | **不得阻塞既有資料管線，且需避免 Cookie 默默失效漏抓比賽** | 使用獨立 `concurrency.group: "unplayed-video-downloader"`（因本 Workflow 對 Git 與 Releases 皆唯讀，不共用 `data-pipeline`）；偵測到 403／驗證失敗／360p 降級守門時，透過 GitHub Issue（label: `yt-cookies-alert`）自動開單或更新提醒更換 Cookie。 |

---

## 二、端到端系統架構與執行流程

```mermaid
flowchart TD
    TRIG["觸發來源\n1. 每日排程：台灣 10:15 (UTC 02:15) / 23:30 (UTC 15:30)\n2. 手動 workflow_dispatch"] --> INIT["環境初始化\nCheckout + Python 3.12 + Node 22 + ffmpeg\n安裝 requirements-crawler.txt / requirements-highlights.txt\n與 yt-dlp[default] / bgutil-ytdlp-pot-provider"]
    INIT --> DB["ADR-01 拉取資料庫\nscripts/state_store.py pull --assets db"]
    DB --> POT["啟動 PO Token 服務\nDocker: brainicism/bgutil-ytdlp-pot-provider\n(127.0.0.1:4416) + /ping 健康檢查"]
    POT --> COOK["安全解碼 Cookie\nYT_COOKIES_BASE64 -> 0o600 暫存檔\n(嚴禁 echo / 記錄至日誌)"]
    COOK --> PRE["前置 Drive 狀態同步\n1. 查 GDRIVE_VIDEOS_FOLDER_ID 既有 video_id 與檔案大小\n2. 輸出 existing_inventory.json\n3. 拉回 live_yt_cache.json / channel_scan_pending.json"]

    PRE --> DL["執行 unplayed_match_downloader.py\n(不帶 --home-proxy，走直連 + cookies + PO Token)\n--no-sync --db-path data/pirates.db\n--existing-video-ids-file existing_inventory.json"]
    DL --> CHECK{"逐筆處理與上傳\n(status == downloaded)"}
    CHECK -->|"一般新片"| UP1["Drive Resumable Upload\n(略過已存在 video_id)"]
    CHECK -->|"合併檔 (含 merged_from)"| UP2["比對 Drive 同名檔大小\n不同則 files.update 覆蓋舊分段"]
    CHECK -->|"分段 (merged_segment / pending)"| SKIP["嚴格略過不上傳"]

    UP1 --> POST["上傳報告與持久化快取\n1. 更新 download_manifest.json / unplayed_matches_report.csv\n2. 回存 live_yt_cache.json / channel_scan_pending.json\n3. 刪除本地 mp4 釋放磁碟"]
    UP2 --> POST
    SKIP --> POST

    POST --> CLEAN["if: always() 強制清理\n輸出 bgutil-provider 尾段日誌\n刪除暫存 cookies.txt 與停止 Docker 容器"]
    CLEAN --> SUM["寫入 $GITHUB_STEP_SUMMARY 執行摘要"]
    SUM --> ALERT{"auth_or_bot_failures > 0\n或 360p 降級守門觸發?"}
    ALERT -->|"是"| ISSUE["actions/github-script@v7\n建立或留言更新單一 Issue\n(label: yt-cookies-alert)"]
    ALERT -->|"否"| DONE["工作流完成 (exit 0)"]
```

---

## 三、Secrets 與環境組態清單

本方案完全不需要 `YOUTUBE_REFRESH_TOKEN`（不執行 YouTube 影片上傳），也不需要任何 Tailscale / NAS 金鑰。

### 3.1 Repository Secrets 對照表

| Secret 名稱 | 狀態 | 用途說明 |
| :--- | :---: | :--- |
| `GOOGLE_CLIENT_ID` | **既有複用** | Google OAuth 2.0 用戶端 ID（與 `sync-highlights.yml` 相同） |
| `GOOGLE_CLIENT_SECRET` | **既有複用** | Google OAuth 2.0 用戶端密鑰 |
| `GOOGLE_REFRESH_TOKEN` | **既有複用** | 具備 Google Drive API 讀寫權限之 Refresh Token |
| `GITHUB_TOKEN` | **內建自動提供** | 拉取 Releases `data-latest` 資料庫與寫入 `yt-cookies-alert` 告警 Issue |
| `YT_COOKIES_BASE64` | **本次新增** | 專用 Google 小號無痕視窗匯出之 Netscape `cookies.txt` 單行 Base64 字串 |
| `GDRIVE_VIDEOS_FOLDER_ID` | **本次新增** | Google Drive 目標資料夾 `pirates_baseball/videos` 之資料夾 ID |

### 3.2 最小權限原則（`permissions`）

本 Workflow **不會**向 Git `main` 提交任何檔案，也**不會**修改 GitHub Releases，因此僅授與唯讀程式碼與寫入 Issue 權限：

```yaml
permissions:
  contents: read
  issues: write
```

---

## 四、模組與檔案變更明細

### 4.1 新增獨立下載核心 `scripts/unplayed_match_downloader.py`（隔離 `muse-unplayed-downloader/`）

> **隔離決策（2026-12-29）**：為避免與既有 Meta Muse Secure VM 部署套件混淆，本方案**完全不修改 `muse-unplayed-downloader/`**，改於主專案建立獨立的 `scripts/unplayed_match_downloader.py`（以原下載器為基底，並補齊雲端化擴充）：

1. **新增 `--existing-video-ids-file <path>` CLI 參數**
   - 讀取外層腳本預先產出之遠端 Drive 檔案清單 JSON：
     ```json
     {
       "video_ids": ["AbCdEfGhIjK", "LmNoPqRsTuV"],
       "filename_sizes": {
         "2026-12-26_AbCdEfGhIjK.mp4": 742819200
       }
     }
     ```
   - 整合至 `scan_channel_new_pirate_videos()`、`_merged_output_already_exists()` 與主迴圈：
     - **一般單檔**：若 `video_id` 已在遠端 `video_ids` 清單中，直接標記 `skipped_existing` 並自 `channel_scan_pending.json` 移除，免重複下載。
     - **同場多連結合併組（含 `merged_from`）**：
       - 若上一份 `prev_manifest_videos` 已記錄相同 `merged_from` 且合併檔存在於 Drive，整組略過。
       - 若 `video_id` 僅以舊單段檔案存在於 Drive，但資料庫現已綁定多個分段需合併，仍須下載分段並產出合併檔，交由外層 Drive 同步腳本以「大小不同」判斷覆蓋上傳。
2. **新增選用 `--pot-server-url` 參數（預設 `None`，支援 `BGUTIL_POT_SERVER_URL`）**
   - 於 `build_ytdlp_command()`、`_probe_video_only_formats()` 與 `fetch_video_metadata_ytdlp()` 透傳 `--extractor-args "youtubepot-bgutilhttp:base_url=<url>"`。
3. **新增雲端工作目錄、配額與磁碟保護參數**
   - `--pending-path`、`--staging-dir`：將狀態與暫存檔隔離至 `RUNNER_TEMP` 工作目錄。
   - `--max-new-downloads <N>`：僅計算實際新下載／嘗試支數（略過既有影片不佔用配額，且不截斷已開始之合併組）。
   - `--min-free-gb <float>`：每支新下載前檢核可用磁碟空間，不足時優雅止損並標記 `deferred`。
4. **擴充 `download_manifest.json` 摘要計數**
   - 於 `summary` 區塊新增 `deferred`、`auth_or_bot_failures` 與 `format_degraded_failures`。
5. **實跑診斷與錯誤擷取加固（`19ccf32`、`99e4270`）**
   - 新增 `_extract_ytdlp_error_tail()`：優先擷取 `stderr` 中的 `ERROR:` 行，避免被 `stdout` 尾行 `null` 遮蔽真實錯誤原因。
   - 擴充 `_is_format_degraded_error()`：同時涵蓋 `360p 合併格式`、`Requested format is not available` 與 `Only images are available`。
   - 格式探測失敗或觸發降級時，自動輸出 `[diag]` 診斷日誌（PO Token 與 `yt-dlp` 警告訊息）。

### 4.2 新增 `scripts/sync_unplayed_videos_to_drive.py`（GitHub Actions 編排與 Drive 同步引擎）

負責銜接 Google Drive API v3 與 `unplayed_match_downloader.py`，核心函式與職責如下：

| 函式名稱 | 職責說明 |
| :--- | :--- |
| `fetch_drive_existing_inventory(drive, folder_id)` | 呼叫 Drive `files().list`（`supportsAllDrives=True`、分頁完整掃描），整理資料夾內既有 `.mp4` 的 `video_id` 集合、`file_id` 與 `size` 對照表，以及 `download_manifest.json`、`unplayed_matches_report.csv`、狀態快取檔之既有 `file_id`。 |
| `pull_runtime_state_from_drive(drive, inventory, work_dir)` | 自 Drive 拉回跨次保存之 `live_yt_cache.json` 與 `channel_scan_pending.json`（不存在時安全建立空檔，不中斷流程）。 |
| `run_downloader_subprocess(args, inventory_path, cookies_path)` | 呼叫獨立之 `scripts/unplayed_match_downloader.py` 執行篩選、下載與同場多影片合併，透傳 `--existing-video-ids-file`、`--pot-server-url`、`--max-new-downloads` 與 `--min-free-gb`（絕不帶 `--home-proxy`）。 |
| `upload_new_and_merged_videos(drive, folder_id, manifest, inventory, ...)` | 嚴格遵循既有同步規則：<br>• 僅上傳 `status == "downloaded"` 之完整檔與合併檔；<br>• 嚴格略過 `merged_segment` 與 `downloaded_segment_pending_merge`；<br>• 若帶 `merged_from` 且 Drive 同名檔大小與本機合併檔不同，呼叫 `files().update` 覆蓋舊版；<br>• 採 16 MB Resumable Upload 並在上傳完成確認後刪除本機 `.mp4` 釋放空間。 |
| `push_reports_and_state_to_drive(drive, folder_id, output_dir, work_dir, inventory)` | 覆蓋更新（無則新建）`download_manifest.json`、`unplayed_matches_report.csv`，以及持久化狀態檔 `live_yt_cache.json`、`channel_scan_pending.json`（建議於資料夾內建 `_state/` 子資料夾隔離）。 |
| `detect_cookie_or_bot_alert(manifest, log_text)` | 綜合 `summary.auth_or_bot_failures`、`summary.format_degraded_failures` 與關鍵錯誤字詞（`_FORMAT_DEGRADED_KEYWORDS` 涵蓋 `360p 合併格式`、`Requested format is not available` 與 `Only images are available`），產出結構化告警 JSON（含受影響 `video_id`、錯誤摘要與建議處置），不寫入任何 Cookie 原文。 |
| `write_step_summary(manifest, upload_stats, alert_info, summary_path)` | 輸出繁體中文 Markdown 表格至 `$GITHUB_STEP_SUMMARY`（含執行/截止時間、新下載、略過、失敗、合併組、上傳／覆蓋支數與尚無 YT 連結場次）。 |

#### 支援 CLI 參數

- `--dry-run`：僅查詢 DB、PO Token 健檢與 Drive 清單比對，不實際下載與上傳。
- `--max-downloads <N>`（預設 `6`）：透傳 `--limit`，控管單次執行時長與 Runner 磁碟用量。
- `--hours-before <H>`（預設 `3.0`）：透傳篩選截止小時數。
- `--channel-scan-days <D>`（預設 `2`）：透傳頻道新片掃描天數。
- `--as-of "<YYYY-MM-DD HH:MM>"`：覆寫台灣基準時間（測試／補抓用）。
- `--skip-upload`：僅測試下載與合併，不上傳至 Google Drive。
- `--pot-server-url <URL>`（預設 `http://127.0.0.1:4416`）：指定 PO Token HTTP Server 位址。
- `--alert-json <path>`：輸出結構化告警資訊檔供後續 `actions/github-script` 步驟讀取。

### 4.3 新增 `.github/workflows/download-unplayed-matches.yml`（參考 YAML 骨架）

> 以下 YAML 版本號（`checkout@v7`、`setup-python@v7`、`setup-node@v7`）完全對齊本倉庫既有 `.github/workflows/*.yml` 慣例。

```yaml
name: 自動下載未開賽比賽影片至 Google Drive

on:
  # 每天台灣時間 10:15 (UTC 02:15，接在 09:41 update-data 之後) 與 23:30 (UTC 15:30) 各執行一次
  schedule:
    - cron: "15 2 * * *"
    - cron: "30 15 * * *"
  workflow_dispatch:
    inputs:
      dry_run:
        description: "僅預檢清單與 Drive 防重比對，不實際下載與上傳"
        required: false
        type: boolean
        default: false
      max_downloads:
        description: "單輪最多處理支數（保護 Runner 14GB 磁碟）"
        required: false
        type: string
        default: "6"
      hours_before:
        description: "篩選執行當下幾小時以前之未開賽場次"
        required: false
        type: string
        default: "3"
      channel_scan_days:
        description: "官方頻道新片掃描回溯天數"
        required: false
        type: string
        default: "2"
      as_of:
        description: "選填：覆寫台灣基準時間（如 2026-12-28 23:30）"
        required: false
        type: string
        default: ""
      skip_upload:
        description: "僅下載與合併驗證，不上傳 Google Drive"
        required: false
        type: boolean
        default: false

permissions:
  contents: read
  issues: write

# 獨立群組：本工作流對 Git 與 Releases 皆唯讀，不阻塞主資料管線 data-pipeline
concurrency:
  group: "unplayed-video-downloader"
  cancel-in-progress: false

jobs:
  download-unplayed:
    runs-on: ubuntu-latest
    timeout-minutes: 120
    steps:
      - name: 檢出專案程式碼
        uses: actions/checkout@v7
        with:
          ref: main

      - name: 設定 Python 3.12
        uses: actions/setup-python@v7
        with:
          python-version: "3.12"
          cache: "pip"
          cache-dependency-path: |
            requirements-crawler.txt
            requirements-highlights.txt

      - name: 設定 Node.js 22（供 yt-dlp 解 YouTube n challenge）
        uses: actions/setup-node@v7
        with:
          node-version: "22"

      - name: 安裝 ffmpeg 與 Python 依賴（含 PO Token 插件）
        run: |
          sudo apt-get update -qq
          sudo apt-get install -y -qq ffmpeg
          python -m pip install -U pip
          pip install -r requirements-crawler.txt -r requirements-highlights.txt
          pip install -U "yt-dlp[default]>=2025.1.15" bgutil-ytdlp-pot-provider

      - name: 拉取最新 SQLite 資料庫（ADR-01 Releases data-latest）
        env:
          GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
        run: |
          python scripts/state_store.py pull --assets db

      - name: 啟動 bgutil-ytdlp-pot-provider Docker 服務
        id: pot
        run: |
          set +e
          docker run -d --name bgutil-provider -p 127.0.0.1:4416:4416 \
            brainicism/bgutil-ytdlp-pot-provider:latest
          READY=false
          for i in $(seq 1 15); do
            if curl -fsS http://127.0.0.1:4416/ping >/dev/null 2>&1; then
              READY=true
              break
            fi
            sleep 2
          done
          if [ "$READY" = "true" ]; then
            echo "ready=true" >> "$GITHUB_OUTPUT"
            echo "PO Token 服務已就緒：http://127.0.0.1:4416"
          else
            echo "ready=false" >> "$GITHUB_OUTPUT"
            echo "::warning::bgutil-ytdlp-pot-provider 啟動或健康檢查逾時，將降級繼續嘗試（受 360p 守門保護）"
          fi

      - name: 安全解碼 YT_COOKIES_BASE64 至暫存檔
        id: cookies
        env:
          YT_COOKIES_BASE64: ${{ secrets.YT_COOKIES_BASE64 }}
          COOKIE_FILE: ${{ runner.temp }}/yt_cookies.txt
        run: |
          if [ -z "$YT_COOKIES_BASE64" ]; then
            echo "::error::未設定 Repository Secret YT_COOKIES_BASE64"
            exit 1
          fi
          umask 077
          python -c "import base64, os, pathlib; pathlib.Path(os.environ['COOKIE_FILE']).write_bytes(base64.b64decode(os.environ['YT_COOKIES_BASE64'].strip()))" \
            || { echo "::error::YT_COOKIES_BASE64 Base64 解碼失敗"; exit 1; }
          echo "path=${COOKIE_FILE}" >> "$GITHUB_OUTPUT"

      - name: 執行下載與 Google Drive 同步
        id: run_dl
        env:
          GOOGLE_CLIENT_ID: ${{ secrets.GOOGLE_CLIENT_ID }}
          GOOGLE_CLIENT_SECRET: ${{ secrets.GOOGLE_CLIENT_SECRET }}
          GOOGLE_REFRESH_TOKEN: ${{ secrets.GOOGLE_REFRESH_TOKEN }}
          GDRIVE_VIDEOS_FOLDER_ID: ${{ secrets.GDRIVE_VIDEOS_FOLDER_ID }}
          COOKIES_PATH: ${{ steps.cookies.outputs.path }}
          INPUT_DRY_RUN: ${{ inputs.dry_run }}
          INPUT_SKIP_UPLOAD: ${{ inputs.skip_upload }}
          INPUT_AS_OF: ${{ inputs.as_of }}
          INPUT_MAX_DOWNLOADS: ${{ inputs.max_downloads || '6' }}
          INPUT_HOURS_BEFORE: ${{ inputs.hours_before || '3' }}
          INPUT_CHANNEL_SCAN_DAYS: ${{ inputs.channel_scan_days || '2' }}
        run: |
          EXTRA_ARGS=()
          if [ "$INPUT_DRY_RUN" = "true" ]; then EXTRA_ARGS+=(--dry-run); fi
          if [ "$INPUT_SKIP_UPLOAD" = "true" ]; then EXTRA_ARGS+=(--skip-upload); fi
          if [ -n "$INPUT_AS_OF" ]; then EXTRA_ARGS+=(--as-of "$INPUT_AS_OF"); fi
          python scripts/sync_unplayed_videos_to_drive.py \
            --db-path data/pirates.db \
            --cookies "$COOKIES_PATH" \
            --pot-server-url http://127.0.0.1:4416 \
            --max-downloads "$INPUT_MAX_DOWNLOADS" \
            --hours-before "$INPUT_HOURS_BEFORE" \
            --channel-scan-days "$INPUT_CHANNEL_SCAN_DAYS" \
            --min-free-gb 2.0 \
            --work-dir "${RUNNER_TEMP}/unplayed_dl_work" \
            --output-dir "${RUNNER_TEMP}/unplayed_dl_out" \
            --alert-json "${RUNNER_TEMP}/yt_alert.json" \
            "${EXTRA_ARGS[@]}"

      - name: Cookie 失效／360p 降級自動告警（單一 Issue 防洗版）
        if: always()
        uses: actions/github-script@v7
        with:
          script: |
            const fs = require('fs');
            const alertPath = `${process.env.RUNNER_TEMP}/yt_alert.json`;
            if (!fs.existsSync(alertPath)) return;
            const alert = JSON.parse(fs.readFileSync(alertPath, 'utf8'));
            if (!alert.should_alert) return;

            const label = 'yt-cookies-alert';
            try {
              await github.rest.issues.getLabel({
                owner: context.repo.owner,
                repo: context.repo.repo,
                name: label,
              });
            } catch (err) {
              if (err && err.status === 404) {
                await github.rest.issues.createLabel({
                  owner: context.repo.owner,
                  repo: context.repo.repo,
                  name: label,
                  color: 'd93f0b',
                  description: 'YT_COOKIES_BASE64 可能失效或觸發 YouTube 風控／360p 降級告警',
                });
              }
            }

            const title = '[告警] GitHub Actions YT_COOKIES_BASE64 可能失效或觸發風控';
            const body = [
              `偵測時間：${alert.detected_at_taipei}`,
              `執行紀錄：${process.env.GITHUB_SERVER_URL}/${process.env.GITHUB_REPOSITORY}/actions/runs/${process.env.GITHUB_RUN_ID}`,
              `認證/風控失敗支數：${alert.auth_or_bot_failures}`,
              `360p 格式降級守門支數：${alert.format_degraded_failures}`,
              `受影響 video_id：${(alert.affected_video_ids || []).join(', ') || '無'}`,
              '',
              '### 建議處置',
              '1. 以專用小號開啟無痕視窗登入 YouTube。',
              '2. 前往 `https://www.youtube.com/robots.txt` 匯出 Netscape 格式 `cookies.txt`。',
              '3. 直接關閉無痕視窗（**切勿點擊登出**）。',
              '4. 轉為單行 Base64 後更新 Repository Secret `YT_COOKIES_BASE64`，完成後關閉本 Issue。',
            ].join('\n');

            const openIssues = await github.rest.issues.listForRepo({
              owner: context.repo.owner,
              repo: context.repo.repo,
              state: 'open',
              labels: label,
            });
            if (openIssues.data.length > 0) {
              await github.rest.issues.createComment({
                owner: context.repo.owner,
                repo: context.repo.repo,
                issue_number: openIssues.data[0].number,
                body,
              });
            } else {
              await github.rest.issues.create({
                owner: context.repo.owner,
                repo: context.repo.repo,
                title,
                body,
                labels: [label],
              });
            }

      - name: 清理暫存 Cookie 與 Docker 容器
        if: always()
        run: |
          echo "=== bgutil-provider container logs (tail 40) ==="
          docker logs --tail 40 bgutil-provider 2>&1 || true
          rm -f "${RUNNER_TEMP}/yt_cookies.txt" "${RUNNER_TEMP}/yt_alert.json"
          docker rm -f bgutil-provider >/dev/null 2>&1 || true
```

> 以上 YAML 與現行 `.github/workflows/download-unplayed-matches.yml` 保持一致。

### 4.4 新增離線單元測試 `tests/test_sync_unplayed_videos_to_drive.py`

全面使用 Mock Google Drive API，不發出任何真實網路請求，涵蓋以下測試案例：

1. **Drive 既有清單解析與防重**：驗證 `fetch_drive_existing_inventory()` 能正確從 `{YYYY-MM-DD}_{video_id}.mp4`、`{video_id}.mp4` 與 `標題 [video_id].mp4` 抽取 `video_id` 並記錄檔名／大小。
2. **合併檔覆蓋 vs 分段略過規則**：
   - `status == "downloaded"` 一般新片 → 觸發 `files.create`。
   - `status == "downloaded"` 且帶 `merged_from`，Drive 同名檔大小不同 → 觸發 `files.update` 覆蓋。
   - `status == "merged_segment"` 或 `"downloaded_segment_pending_merge"` → 嚴格略過不上傳。
3. **`--existing-video-ids-file` 整合測試**：驗證 `unplayed_match_downloader.py` 正確跳過遠端已存在影片，且合併組遇到未合併舊檔時不會誤判略過。
4. **告警偵測邏輯**：分別模擬 `auth_or_bot_failures > 0`、`format_degraded_failures > 0` 與一般網路逾時，驗證前兩者觸發 `should_alert = True`、後者為 `False`。
5. **零機密外洩驗證**：驗證 `write_step_summary()`、`detect_cookie_or_bot_alert()` 與日誌皆不會包含任何 Cookie 內容或明文 Token。
6. **錯誤擷取與格式降級分類驗證（`19ccf32`、`99e4270`）**：驗證 `_extract_ytdlp_error_tail()` 優先取 `stderr` `ERROR:` 行避開 `stdout` 尾行 `null`，且 `_is_format_degraded_error()` 與 `detect_cookie_or_bot_alert()` 能正確識別 `Requested format is not available` 與 `Only images are available`。

### 4.5 實作完成後同步更新文件

- `PROJECT_FILES.md`：登記新增的 `scripts/sync_unplayed_videos_to_drive.py`、`.github/workflows/download-unplayed-matches.yml` 與 `tests/test_sync_unplayed_videos_to_drive.py`。
- `ARCHITECTURE.md`：更新子系統五（4 → 5 支 Workflows）與 6.1 節部署拓撲，標註可於 Meta Muse VM 與 GitHub Actions 雙模切換。
- `README.md`：補入第 5 支 Workflow 與 `YT_COOKIES_BASE64` / `GDRIVE_VIDEOS_FOLDER_ID` 設定說明。

---

## 五、PO Token（`bgutil-ytdlp-pot-provider`）整合與驗證

### 5.1 為什麼選用 Docker 模式而非現場編譯？

- GitHub Actions `ubuntu-latest` 原生預裝 Docker，`docker run -d` 拉取 `brainicism/bgutil-ytdlp-pot-provider:latest` 僅需約 10–20 秒，免除每次在 Runner 上 `npm install` 與 `tsc` 編譯時間，也不污染專案 `node_modules`。
- `bgutil-ytdlp-pot-provider` 的 `yt-dlp` Python 插件預設連線 `http://127.0.0.1:4416`，零額外設定即可於 YouTube extractor 執行時自動申請 PO Token。

### 5.2 PO Token 生效診斷指令

在 M3 首次驗證時，可於 Workflow 暫時加上以下檢查確認插件確實載入並成功取得 PO Token：

```bash
python -m yt_dlp -v --skip-download --dump-single-json \
  --js-runtimes node --remote-components ejs:github \
  --cookies "$COOKIES_PATH" \
  "https://www.youtube.com/watch?v=<TEST_VIDEO_ID>" 2>&1 \
  | grep -E "\[pot:bgutil|PO Token|format" | head -n 40
```

- **預期訊號**：日誌出現 `[pot:bgutil:http]`，且回傳格式清單包含純視訊高畫質分流（`height >= 720`、`acodec == "none"`），而非僅剩 `format 18`（360p）。

### 5.3 容器異常降級策略

- 若 Docker Hub 限速或 `/ping` 健康檢查逾時，Workflow 不直接中止，而是發出 `::warning::` 並繼續嘗試下載。
- 由於 `unplayed_match_downloader.py` 已內建 360p 降級守門，即使缺少 PO Token 導致 YouTube 只回傳 `format 18`，程式也會主動拒絕寫入劣質檔並回報 `format_degraded_failures` 觸發告警，絕不污染 Google Drive 影片庫。

---

## 六、`YT_COOKIES_BASE64` 安全建立與維運 SOP

### 6.1 匯出步驟（務必使用專用小號）

1. **建立／使用專用 Google 小號**：切勿使用主力 Google 帳號，降低風控波及與日常活動造成 Session 旋轉的機率。
2. **開啟瀏覽器無痕視窗**並登入該專用小號的 YouTube。
3. 在同一無痕視窗開啟 `https://www.youtube.com/robots.txt`（避免一般首頁操作立即觸發 Cookie 輪換）。
4. 使用擴充功能（如 *Get cookies.txt LOCALLY*）匯出 **Netscape 格式** `cookies.txt`。
5. **直接關閉整個無痕視窗（絕對不要點擊「登出」）**，避免伺服器端立即撤銷該 Session。
6. 將檔案轉為單行 Base64 字串：
   - **Windows PowerShell**：
     ```powershell
     [Convert]::ToBase64String([IO.File]::ReadAllBytes("cookies.txt")) | Set-Clipboard
     ```
   - **Linux / macOS**：
     ```bash
     base64 -w 0 cookies.txt
     ```
7. 前往 GitHub Repository → **Settings → Secrets and variables → Actions**，新增或覆蓋 Secret **`YT_COOKIES_BASE64`**。
8. **立即刪除本機明文 `cookies.txt`**，並確認絕不放入專案目錄或提交 Git（根目錄 `.gitignore` 亦已排除 `cookies*.txt`）。

### 6.2 CI 機密防洩漏紅線

- 禁止在 Workflow 中 `echo`、`cat` 或 `set -x` 印出解碼後的 Cookie 內容。
- 暫存檔必須建立於 `${RUNNER_TEMP}` 並設 `umask 077`（權限 `0o600`）。
- 嚴禁透過 `actions/upload-artifact` 上傳包含 `cookies`、原始日誌未遮罩輸出或工作暫存目錄。
- 收尾步驟必須標記 `if: always()`，確保無論成功、失敗或取消都能清除 `${RUNNER_TEMP}/yt_cookies.txt`。

---

## 七、分階段實作順序與驗收閘道（Milestones M1–M4）

| 階段 | 工作項目 | 驗收條件 |
| :---: | :--- | :--- |
| **M1** | 建立獨立 `scripts/unplayed_match_downloader.py`（`--existing-video-ids-file`、`--pot-server-url`、`--max-new-downloads`、`--min-free-gb`、`auth_or_bot_failures`／`format_degraded_failures` 摘要），隔離 `muse-unplayed-downloader/` | ✅ 已完成（已通過離線測試與本機 `--dry-run` 煙霧測試）。 |
| **M2** | 新增 `scripts/sync_unplayed_videos_to_drive.py` 與離線測試 `tests/test_sync_unplayed_videos_to_drive.py` | ✅ 已完成（`pytest tests/test_sync_unplayed_videos_to_drive.py` 全數通過；`scripts/check_privacy_hygiene.py` 通過）。 |
| **M3** | 新增 `.github/workflows/download-unplayed-matches.yml` 並設定 `YT_COOKIES_BASE64`、`GDRIVE_VIDEOS_FOLDER_ID`；完成 4 筆實跑修正（`4a0c243`、`19ccf32`、`a7aa6c5`、`99e4270`） | ✅ 已完成（Run `#52548112657`，總耗時 **3m32s**）：Node 22＋`yt-dlp[default]`＋`bgutil-ytdlp-pot-provider` v2.0.2 `/ping` 就緒；Drive 盤點 160 支 `.mp4` 精準略過 7 支；雙段 720p 原片（`6AhLZ2oKFAk`、`gx8x6MyLuiA`）下載並以 `ffmpeg concat_copy` 3 秒合併為 `2026-12-27_6AhLZ2oKFAk.mp4`；`files.update` 覆蓋上傳與零告警清理。 |
| **M4** | 啟動每日排程觀察 7–14 天，並更新 `PROJECT_FILES.md`、`ARCHITECTURE.md`、`README.md` | 🔄 進行中（7–14 天排程觀察期；`PROJECT_FILES.md` / `ARCHITECTURE.md` / `README.md` 已同步更新）。依下方 Decision Gate 決定長駐或搬遷。 |

---

## 八、風險評估、觀察指標與搬遷備案（Decision Gate）

### 8.1 預期風險與對策

| 風險情境 | 影響 | 對策 |
| :--- | :--- | :--- |
| Azure 機房浮動 IP 導致 Cookie 提早失效 | 當輪下載失敗、產生 `yt-cookies-alert` Issue | 依 Issue 提醒花 1 分鐘重匯出小號 `YT_COOKIES_BASE64`；滑出 2 天窗口之影片由 `channel_scan_pending.json` 續追最長 14 天。 |
| 週末比賽過多超過 6 支 | 單輪僅抓前 6 支 | 每日 2 次排程（10:15 / 23:30）合計可處理 12 支，亦可手動調整 `max_downloads` 補抓。 |
| GitHub Actions Runner 磁碟不足 | 下載中斷 | 每支上傳完畢即刪除本地檔案＋ `< 2 GB` 空間止損防呆。 |
| `bgutil-ytdlp-pot-provider` 映像版本異動 | PO Token 暫時失效 | 驗證穩定後可將 Docker tag 釘選至明確版本號（而非浮動 `:latest`）。 |
| 上傳時遇 Drive 短暫 5xx / 限流 | 單支未上傳 | `Resumable Upload` 內建退避重試，失敗者保留於下一輪重新補傳（Drive 清單中不存在即不會漏掉）。 |

### 8.2 兩週觀察門檻（Decision Gate）與零重寫搬遷路徑

- **維持 GitHub Actions（$0 零額外維運）**：若啟用 `bgutil-ytdlp-pot-provider` 後，2 週內 Cookie 失效或 360p 降級告警 **≤ 1 次／2 週**，即維持本方案長期運作。
- **啟動搬遷備案**：若 2 週內告警頻率 **≥ 3 次／週**，代表 GitHub Actions（Azure 美國機房）IP 風控過嚴。此時可直接原封不動保留 `unplayed_match_downloader.py` 與 `scripts/sync_unplayed_videos_to_drive.py`，僅更換執行宿主：

| 搬遷目標 | 預期改善點 | 需改動範圍 |
| :--- | :--- | :--- |
| **Google Cloud Run Jobs（`asia-east1` 台灣彰化）** | 與匯出 Cookie 同區、進 Google Drive 走內網骨幹、月費接近 $0 | 將 Workflow 步驟包成 1 份 Dockerfile＋Cloud Scheduler＋Secret Manager |
| **亞洲固定 IP 小型 VPS（東京／新加坡）** | **固定單一 IP，Cookie 壽命最長**、原生保留跨天斷點續傳 | `crontab`＋`flock`＋同一個 Docker Compose 跑 `bgutil-provider` |
