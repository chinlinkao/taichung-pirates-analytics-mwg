# 新場次自動入列 Google Sheet 與 Gemini 精華自動化設定指南

本指南說明如何啟用 **Google Sheets API**、更新本機與 GitHub Actions 之 OAuth 授權（`spreadsheets` scope），並操作「三頁雙佇列」新場次自動入列工具 `src/batch_queue_enqueue.py`。

---

## 一、三頁雙佇列架構總覽

線上 Google Sheet（Spreadsheet ID：`1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M`）採用三頁雙佇列架構：

| 分頁名稱 | 編號前綴 | 角色與用途 |
| :--- | :---: | :--- |
| `CONFIG` | — | 全域控制開關、共用配額（`COOLDOWN_HOURS`、`DAILY_CAP`、`CONSECUTIVE_FAILS`）與優先佇列參數 |
| `new_games_queue` | `N001`、`N002`… | **新比賽優先分頁**：由每日 `update-data.yml` 呼叫 `src/batch_queue_enqueue.py` 自動寫入 `PENDING`，`Code.gs` 優先插隊派發 |
| `baseball_pa_batch_queue` | `G001`–`G170` | **歷史補剪分頁**：既有舊比賽佇列，僅於 `new_games_queue` 無 `PENDING` 且未超過 `WAVE_END_JOB_ID` 時派發 |

> [!NOTE]
> `src/batch_queue_enqueue.py` 寫入前會**同時讀取 `new_games_queue` 與 `baseball_pa_batch_queue` 聯集去重**（比對 `yt_video_id`、`youtube_url`、`youtube_url_2` 與 `official_game_id`），並排除本地 `data/gemini_manifests/` 已有快取或資料庫 `match_highlights` 已有精華的場次，絕不重複入列舊比賽。
>
> **對應 Gemini App 技能封裝包（已納入版控）**：
> - `gemini_skills/baseball-pa-batch-dispatcher.zip`（外層雙佇列單場隔離調度與回寫）
> - `gemini_skills/baseball-pa-highlight-clipper-gemini-vm.zip`（內層 Stage 0–3 剪輯與 16 道硬卡控核心）

---

## 二、Google Cloud Console 啟用 Google Sheets API 與更新 Scopes

1. 前往 [Google Cloud Console](https://console.cloud.google.com/) 並選擇既有 OAuth 專案。
2. 前往「API 和服務」→「程式庫」，搜尋並啟用 **Google Sheets API**。
3. 前往「OAuth 同意畫面（OAuth consent screen）」→「編輯應用程式」→「範圍（Scopes）」，新增以下 Scope（保留原有 Drive 與 YouTube Scopes）：
   - `https://www.googleapis.com/auth/spreadsheets`
4. 確認發布狀態維持「**正式版 (In Production)**」，避免 Refresh Token 於 7 天後過期。

---

## 三、重跑 OAuth 授權並更新 `.env` 與 GitHub Secrets

`scripts/setup_google_oauth.py` 的 `--mode drive` 已升級為同時請求 **Drive + Sheets** 權限，並維持 `--mode youtube` 為純 YouTube（避免品牌帳戶授權被阻擋）。

### 1. 本機更新 `GOOGLE_REFRESH_TOKEN` 與 `GDRIVE_BATCH_QUEUE_SHEET_ID`

```powershell
.venv\Scripts\python.exe scripts/setup_google_oauth.py --mode drive --write-env
```

- 腳本會開啟瀏覽器請你登入 Google Drive / 試算表所屬的主帳號。
- 授權完成後，會自動偵測 `pirates_baseball/highlights` 資料夾 ID 與 `baseball_pa_batch_queue` 試算表 ID，並安全合併寫入 `.env`（不會覆蓋既有 `GEMINI_API_KEY` 或 `YOUTUBE_REFRESH_TOKEN`）。
- 若未自動偵測到試算表 ID，可手動加上 `--sheet-id 1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M` 重跑，或直接於 `.env` 新增：
  ```env
  GDRIVE_BATCH_QUEUE_SHEET_ID=1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M
  ```

### 2. 更新 GitHub Repository Secrets

前往 GitHub 專案 `Settings` → `Secrets and variables` → `Actions`：

| Secret 名稱 | 操作 | 值／說明 |
| :--- | :---: | :--- |
| `GOOGLE_REFRESH_TOKEN` | **更新** | 貼上剛以 `--mode drive` 取得的新 Refresh Token（含 `drive` 與 `spreadsheets` scopes） |
| `GDRIVE_BATCH_QUEUE_SHEET_ID` | **新增** | `1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M` |

---

## 四、本機試跑與常用 CLI 維運指令

### 1. 預覽待入列新場次（零寫入、`--dry-run`）

```powershell
.venv\Scripts\python.exe src/batch_queue_enqueue.py --since 2026-12-01 --dry-run
```

> 若只想離線驗證本地快取不連線 `myscore.games`，可加上 `--parse-only`。

### 2. 正式寫入 `new_games_queue`

```powershell
.venv\Scripts\python.exe src/batch_queue_enqueue.py --since 2026-12-01
```

### 3. 寫入並於常駐監控模式下自動喚醒 `COMPLETED`

```powershell
.venv\Scripts\python.exe src/batch_queue_enqueue.py --since 2026-12-01 --reactivate-completed
```

> 僅在目標為優先分頁、`CONFIG!STATUS == COMPLETED` **且** `CONFIG!PRIORITY_BUCKET_SIZE == 0` 時才會將狀態改回 `ACTIVE`；`PAUSED` 與 `AUTO_PAUSED` 永遠不會被覆蓋。

### 4. 明確補派指定舊場次（忽略 `--since`）

```powershell
# 補派至優先分頁 new_games_queue（N 編號）
.venv\Scripts\python.exe src/batch_queue_enqueue.py --backfill-match-ids 9164 --dry-run

# 指定補派回舊比賽分頁 baseball_pa_batch_queue（沿用 G171+ 編號）
.venv\Scripts\python.exe src/batch_queue_enqueue.py --backfill-match-ids 9164 --target-sheet baseball_pa_batch_queue --dry-run
```

---

## 五、`CONFIG!PRIORITY_BUCKET_SIZE` 熱切換說明

無需修改任何程式碼，直接於線上 `CONFIG` 分頁調整即可即時生效：

| 設定值 | 監控模式 | Gmail Monitor 配置 | `PRIORITY_WAVE_END_JOB_ID` |
| :---: | :--- | :--- | :--- |
| `0`（預設） | 常駐單一監控 | 預建 1 條 `[BASEBALL_PA_NEW]` 常駐監控（佔 1/25 名額，免每週手動建立） | 不啟用（留空即可） |
| `1` | 每場獨立新對話串 | 每筆新賽需預建對應 `[BPA_NXXX]` 監控 | 填寫已建監控的最後編號（例如 `N005`） |

---

## 六、常見問題排除

- **`ACCESS_TOKEN_SCOPE_INSUFFICIENT` / `invalid_scope`**：
  - 表示現有 `GOOGLE_REFRESH_TOKEN` 尚未包含 `https://www.googleapis.com/auth/spreadsheets`。請重跑 `scripts/setup_google_oauth.py --mode drive --write-env`，並同步更新 GitHub Secret `GOOGLE_REFRESH_TOKEN`。
- **`Google Sheets API has not been used in project ... or it is disabled`**：
  - 請至 Google Cloud Console →「API 和服務」→「程式庫」啟用 **Google Sheets API**，稍候 1–2 分鐘再重試。
- **新賽已入列但 `Code.gs` 沒有派工**：
  - 檢查 `CONFIG!STATUS` 是否為 `PAUSED` 或 `AUTO_PAUSED`。`batch_queue_enqueue.py` 為保護配額與熔斷機制，會**保留原暫停狀態**僅輸出 `[WARN]` 提醒，需人工排查後手動改回 `ACTIVE`。
- **某場已完賽卻未出現於 `--dry-run` 清單**：
  - 請依序確認 6 項條件：
    1. `matches.away_score` 與 `home_score` 皆非 `NULL`；
    2. `match_videos` 已有配對的原比賽 YouTube 影片；
    3. 官網 `show_text.php` 已有實質逐打席文字紀錄（`match_events > 0`）；
    4. `new_games_queue` 與 `baseball_pa_batch_queue` 兩分頁（含 `youtube_url_2`）皆尚無相同 `yt_video_id` 或 `official_game_id`；
    5. `data/gemini_manifests/` 尚無對應 `{yt_video_id}.json`，且 `match_highlights` 尚無精華關聯；
    6. `match_date_iso` 不早於 `--since` 參數（預設 `2026-12-01`）。
- **GitHub Actions `update-data.yml` 出現警告但未失敗**：
  - 該步驟採「失敗僅輸出 `::warning::`」設計，避免 Sheets API 暫時異常或 Secrets 尚未補齊時阻斷每日賽果更新與戰情看板部署。

---

## 七、Phase 3：雲端自動合併排程、GAS 事件觸發與全閉環驗收清單

### 1. `.github/workflows/sync-highlights.yml` 新增參數與排程

`sync-highlights.yml` 現已啟用每 3 小時定時排程（`cron: "17 */3 * * *"`，與 `update-data.yml` 共用 `concurrency: data-pipeline` 防重疊），並提供以下 `workflow_dispatch` 輸入：

| 參數名稱 | 預設值 | 用途說明 |
| :--- | :---: | :--- |
| `auto_merge_segments` | `true` | 上傳前先安裝 `ffmpeg` 並呼叫 `src/highlights_merge.py` 無損合併未合併場次（全域掃描時自動啟用 `--merge-min-stable-sec 180` 防競態） |
| `merge_only` | `false` | 僅透過 Drive API 雲端無損合併與型態 B 零流量收攏並存回 Drive（**不上傳 YouTube、不消耗每日配額**，亦不觸發 commit 與部署） |
| `writeback_sheet` | `false` | 上傳成功後啟用 `--writeback-sheet` 雙分頁聯掃回寫 Google Sheet `Q`/`R` 欄（`yt_highlight_url` / `merge_status`；定時排程在有 `GDRIVE_BATCH_QUEUE_SHEET_ID` 時自動開啟） |

### 2. 選配事件驅動橋接（`scripts/gas/trigger_sync_highlights.gs`）

- 完整部署步驟請參閱 [scripts/gas/README.md](../scripts/gas/README.md) 第二章。
- 該腳本每 30 分鐘優先掃描 `new_games_queue`、次掃 `baseball_pa_batch_queue` 的 `DONE` / `NEEDS_REVIEW` 列：
  - 若 Google Drive `uploaded/` 已有主精華影片，直接回寫 `merge_status = ALREADY_UPLOADED`；
  - 否則呼叫 GitHub REST API 觸發 `sync-highlights.yml`（帶入精準 `subfolder`、`auto_merge_segments: true`、`merge_only: false`、`writeback_sheet: true`），並先標記 `merge_status = TRIGGERED`。

### 3. 端到端全閉環實機驗收 SOP

1. **推送程式碼並驗證 `merge_only`（零配額消耗）**：
   - 於 GitHub Actions 手動觸發 `sync-highlights.yml`，勾選 `merge_only: true`、`dry_run: true`（或指定單一未合併 `subfolder`），確認 `ffmpeg` 正常安裝、合併引擎偵測正確且未觸發 `deploy-pages`。
2. **歷史大量累積場次清倉**：
   - 若有多場未合併分段，可先使用 `sync-highlights.yml`（`merge_only: true`）或通道 B `notebooks/colab_highlights_merge.ipynb`（免費 CPU Runtime ＋ `--stage-local-dir`）純合併回存 Drive，再交由每 3 小時排程依 `max_uploads=25` 分批上傳 YouTube。
3. **部署 GAS 觸發器並執行唯讀預覽**：
   - 貼上 `scripts/gas/trigger_sync_highlights.gs`、設定 `GITHUB_PAT`，先執行 `previewSyncHighlightsCandidates` 驗證候選列與 `subfolder` 精準度，再執行 `setupSyncHighlightsTrigger`。
4. **真實新比賽閉環驗收**：
   - 確認依序跑通：`myscore.games` 出文字紀錄 → `update-data.yml` 自動寫入 `new_games_queue`（`PENDING`, `N001+`）→ `Code.gs` 優先插隊寄信 `[BASEBALL_PA_NEW]` → Gemini App 常駐 Gmail Monitor 執行剪輯並回寫 `new_games_queue` `DONE` → `trigger_sync_highlights.gs`（或定時排程）觸發 `sync-highlights.yml` → 自動無損合併、上傳 YouTube、回寫 `Q`/`R` 欄 `MERGED_UPLOADED`、同步 Track M 與部署 GitHub Pages。
5. **已上傳精華賽事整場重切與覆蓋**：
   - 若既定已上傳場次因截斷、跨棒錯位或 Skill 規則修正需要重跑覆蓋，請依 [HIGHLIGHTS_RECLIP_SOP.md](HIGHLIGHTS_RECLIP_SOP.md) 的 5 大防踩雷鐵則與 5 階段步驟執行（涵蓋 Drive 舊夾封存移出、Sheet 重置、註冊表／SQLite 孤兒列清理與 ADR-01 快照同步）。
