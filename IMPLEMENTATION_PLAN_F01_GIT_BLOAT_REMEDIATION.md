# 台中小海盜棒球數據庫 — [P0] F-01：Git 儲存庫體積雪崩全面治理實作計畫

> **文件編號**：F-01 / `IMPLEMENTATION_PLAN_F01_GIT_BLOAT_REMEDIATION.md`  
> **建立日期**：2026-12-25  
> **嚴重等級**：**P0（高優先級長期穩定性風險）**  
> **適用對象**：AGY（AI Coding Agent）與專案維護者  
> **前置／配套計畫**：  
> - SQLite 與大型側車檔卸載細部規格：[IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md](IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md)（ADR-01）  
> - 系統架構與開發規範：[ARCHITECTURE.md](ARCHITECTURE.md)、[PROJECT_FILES.md](PROJECT_FILES.md)、[AGENTS.md](AGENTS.md)

---

## 0. AGY 開工前強制核查清單（Pre-Flight Discovery）與實測基線

> **嚴禁未量測先動工**：開始修改程式前，必須先於本機唯讀執行以下 5 項診斷，取得本儲存庫的「膨脹基線數據」並核對與本節紀錄是否一致；若實測趨勢惡化，應先調整執行優先序。

1. **量測 `.git` 實際儲存庫體積與歷史最大檔案 Top 15**：
   ```powershell
   git count-objects -vH
   git rev-list --objects --all | git cat-file --batch-check="%(objecttype) %(objectname) %(objectsize) %(rest)" | Where-Object { $_ -like "blob *" } | Sort-Object { [int64]($_ -split " ")[2] } -Descending | Select-Object -First 15
   ```
2. **量測各路徑於 packfile 內之實際磁碟佔用（含 base / delta 效率）**：
   ```powershell
   git rev-list --objects --all | git cat-file --batch-check="%(objecttype) %(objectname) %(objectsize:disk) %(objectsize) %(rest)" | Select-String "^blob " | ForEach-Object { $p = $_.Line -split " ", 5; [PSCustomObject]@{ Disk=[int64]$p[2]; Raw=[int64]$p[3]; Path=$p[4] } } | Group-Object Path | ForEach-Object { [PSCustomObject]@{ Path=$_.Name; Count=$_.Count; DiskMB=[math]::Round((($_.Group | Measure-Object Disk -Sum).Sum / 1MB), 2); RawMB=[math]::Round((($_.Group | Measure-Object Raw -Sum).Sum / 1MB), 2) } } | Sort-Object DiskMB -Descending | Select-Object -First 25 | Format-Table -AutoSize
   ```
3. **盤點近 30 天提交頻率與自動化提交佔比**：
   ```powershell
   git log --since="30 days ago" --oneline | Measure-Object -Line
   git log --since="30 days ago" --format="%s" | Group-Object | Sort-Object Count -Descending | Select-Object -First 15 Count, Name | Format-Table -AutoSize
   ```
4. **確認遠端儲存庫可見性與體積**：
   - 確認 GitHub Repo `chinlinkao/taichung-pirates-analytics-mwg` 之 `private` / `size` 欄位與分支保護狀態。
5. **抽樣檢驗幽靈提交（僅時間戳變動）與 JSON 流水號漂移**：
   - 對最近 30 次 `chore(data)` 比對排除 `meta.generated_at`、`meta.last_fetched_at`、`teams[].last_fetched_at` 後之 `pirates.json`。
   - 對最近 30 次 `chore(highlights)` 比對排除 `meta.generated_at` 後之 `player-clips.json`，並統計相鄰版本間 `(video_id, event_index)` 對應 `id` 之變動筆數。

### 0.1 2026-12-25 實測基線紀錄

- **本機 `.git` 體積**：**82.62 MiB**（未封包散落物件 `47.43 MiB` / 618 個 ＋ Packfile `35.19 MiB` / 5,167 個 / 4 packs）。
- **遠端 GitHub 儲存庫**：`chinlinkao/taichung-pirates-analytics-mwg` 確認為 **PUBLIC**，遠端體積 **55,557 KB（~54.3 MiB）**，預設分支 `main`。
- **提交量加速趨勢**：
  - `2026-11`：**56 commits** → `2026-12`：**214 commits**（單月暴增 **3.8×**）。
  - 近 30 天合計 **254 commits**，其中自動化排程佔 **143 次（56%）**：`chore(highlights)` **81 次**、`chore(data)` **62 次**。
- **歷史磁碟佔用 Top 8（依 `objectsize:disk` 實測）**：

| 排名 | 檔案／目錄 | 歷史版本數 | Base / Delta | 實佔磁碟 (DiskMB) | 原始累計 (RawMB) | 單版均佔 (KB) | 現況與風險判定 |
| :---: | :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| 1 | `data/pirates.db` | 188 | 22 / 166 | **48.91 MB** | 884.73 MB | **266.4 KB** | **主兇**；現 5.28 MB 二進位 B-tree 頁擾動嚴重 |
| 2 | `web/public/data/player-clips.json` | 119 | 19 / 100 | **11.58 MB** | 467.20 MB | **99.7 KB** | 單行 **4.18 MB**（gz 381.5 KB）；卸載 DB 後將成第一大元兇 |
| 3 | `web/public/data/highlights_index.json` | 34 | 21 / 13 | **3.35 MB** | 30.13 MB | **100.8 KB** | 單行 **1,011.7 KB**（gz 120.3 KB，142 場）；距 1,024 KB 黃燈僅差 ~12 KB |
| 4 | `web/public/gameday/*`（191 檔） | 1,005 | 28 / 977 | **2.28 MB** | 82.92 MB | 2.3 KB | 已有 `_write_text_if_changed`，工作區合計 **15.79 MB** |
| 5 | `web/public/data/pirates.json` | 178 | 19 / 159 | **1.27 MB** | 74.70 MB | 7.3 KB | 單行 **454.8 KB**；受 `last_fetched_at` 影響高頻幽靈提交 |
| 6 | `data/gemini_manifests/*` | 203 | 51 / 152 | **1.04 MB** | 8.32 MB | 5.2 KB | 單場獨立純文字檔，線性成長可控 |
| 7 | `data/segment_durations_manifest.json` | 5 | 5 / 0 | **0.84 MB** | 10.99 MB | **171.0 KB** | 現 **2.36 MB**（56,468 行）、尚未形成 delta，後續增幅極快 |
| 8 | `data/review_pages/*` | 748 | 52 / 696 | **0.69 MB** | 10.14 MB | 0.9 KB | 已去重，體積可控 |

- **前 5 項衍生資料檔合計**：`48.91 + 11.58 + 3.35 + 1.27 + 0.84` ＝ **65.95 MB**（佔整體歷史 Blob 磁碟空間主導比例）。
- **幽靈提交與 ID 漂移實測**：
  - 近 30 次 `chore(data)` 抽樣：**21 / 30（70%）** 在排除 `meta.generated_at`、`meta.last_fetched_at`、`teams[].last_fetched_at` 後完全無實質賽事異動。
  - 近 30 次 `chore(highlights)` 抽樣：**9 / 30（30%）** 之 `player-clips.json` 僅 `meta.generated_at` 變動卻被連帶提交。
  - `player-clips.json` 相鄰 Track M 重匯提交（`8124423→2b1de26`、`0bb4bd1→8124423`、`8f39819→0bb4bd1`、`a310b9d→8f39819`）：每次出現 **98–165 筆** SQLite `id` 流水號漂移，嚴重破壞 Git delta 壓縮效率。
- **既有大型單一非資料二進位檔**：`gemini_skills/baseball-pa-highlight-clipper-gemini-vm.zip`（0.10 MB，1 blob）。

---

## 1. 五大膨脹根因（R1–R5）、範圍邊界與目標

### 1.1 五大膨脹根因診斷

| 編號 | 根因類型 | 實測證據與程式碼位置 | 影響 |
| :---: | :--- | :--- | :--- |
| **R1** | **高頻異動二進位與大型側車檔進 Git** | `data/pirates.db`（5.28 MB 二進位）與 `data/segment_durations_manifest.json`（2.36 MB，56,468 行）隨排程直寫 `main`。 | 佔目前歷史體積絕對多數，且隨賽程線性惡化。 |
| **R2** | **70% `chore(data)` 為幽靈空轉提交** | `src/parse.py:762` 每次刷新將 HTML `mtime` 寫入 `teams.last_fetched_at` → `src/export_json.py:154` 輸出至 `pirates.json`（9 支當季隊伍皆變動）→ `.github/workflows/update-data.yml` 差異偵測漏掉排除 `meta.last_fetched_at` 與 `teams[].last_fetched_at`；同時 `src/youtube_sync.py:1112` 無條件覆寫 `updated_at`。 | 憑空製造 2/3 以上無效提交、DB 重存與 Pages 重部署。 |
| **R3** | **時間戳連坐重提交（30% `player-clips.json` 白提交）** | `src/export_clips_json.py:200` 與 `src/export_json.py:328` 無條件寫入 `datetime.now()`；`.github/workflows/sync-highlights.yml` 任一精華檔異動即連帶 `git add` 僅時間戳變動的 `player-clips.json`。 | 每次精華同步額外寫入無意義 4.18 MB Blob。 |
| **R4** | **單體 JSON 冷熱混放 ＋ `id` 漂移 ＋ 雙寫陷阱** | 1. `player-clips.json`（4.18 MB）混放 2024（140.7 KB）＋ 2025（1,504.7 KB）冷資料與 2026（2,498.2 KB）熱資料，且 Track M 重匯引發 98–165 筆 SQLite `AUTOINCREMENT id` 漂移。<br>2. `scripts/build_highlights_index.py:1669-1710` 即使觸發分片（`highlights_meta.json` ＋ `highlights_<YYYY>.json`），仍無條件寫出單體 `highlights_index.json`，突破 1,024 KB / 200 場門檻後將變成**單體＋分片雙倍寫入**。 | 卸載 DB 後，靜態 JSON 仍會每季雪球式膨脹。 |
| **R5** | **高頻單支微提交與缺乏體積防線** | `sync-highlights.yml` 每 3 小時排程＋GAS 事件觸發常出現「1 支精華 1 個 Commit」；`scripts/check_privacy_hygiene.py` 尚未阻擋 DB 復發或大型二進位檔進入追蹤。 | 缺乏結構性閘道，未來新增衍生檔易重演膨脹。 |

### 1.2 範圍邊界（與 ADR-01 分工）
- **本計畫（F-01）主責**：
  - Phase 0：確定性輸出（Write-If-Changed）、消除 `last_fetched_at` / `generated_at` 幽靈提交、Workflow 逐檔語意比對。
  - Phase 3：`highlights_index` 純分片切換（停寫單體）、`player-clips` 年度冷熱分片與確定性片段 ID 去漂移。
  - Phase 4：`check_privacy_hygiene.py` 體積與二進位防線、GAS 觸發節流（debounce）、本機無害 `git gc`、達門檻時選配之 `git filter-repo` Runbook。
- **ADR-01（`IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md`）主責**：
  - Phase 1–2：以純標準庫 `scripts/state_store.py` 將 `data/pirates.db` 與 `data/segment_durations_manifest.json` 卸載至 GitHub Releases（`data-latest` ＋ `data-backup-YYYY-MM`），`main` 僅留 `< 5 KB` 權威指標 `data/pipeline_state.json`。
- **明確排除（Out-of-Scope）**：
  - 本階段**不**導入付費雲端儲存（維持 NT\$ 0 / 月、零新帳號）。
  - 本階段**不**強行把 `web/public/gameday/*.html`（191 檔 / 2.28 MB packed）移出 Git，以維持純靜態部署與 `cd web && npm test` 開箱即測體驗（達 Tier 2 門檻後再啟動）。

### 1.3 非功能性目標
- **預算上限**：嚴格維持 **NT\$ 0 / 月**，不新增第三方帳號。
- **體積收斂目標**：全面落地後，年度 `.git` 淨增量由未治理預估的 600–850 MB/年降至 **< 10–20 MB/年（降幅 > 96%）**。
- **相容性不退化**：維持 `AGENTS.md` 規範——Vanilla TypeScript、純靜態 `public/data/*.json`、Vite `base: './'`、零後端 API、`player_uid` 跨季歸戶、排除 `coach_pitch_888`。

---

## 2. 四層防禦目標架構藍圖與關鍵子決策

### 2.1 目標架構圖

```mermaid
flowchart TB
    subgraph P1["支柱 1：立即止血 (Phase 0)"]
        A1["Write-If-Changed 確定性輸出\n(export_json / export_clips_json / youtube_sync)"]
        A2["排除 last_fetched_at 與逐檔暫存\n(parse.py / update-data.yml / sync-highlights.yml)"]
    end

    subgraph P2["支柱 2：ADR-01 狀態卸載 (Phase 1-2)"]
        B1["scripts/state_store.py (純標準庫)\nCopy-on-Write 推送至 GitHub Release: data-latest"]
        B2["Git main 僅保留 data/pipeline_state.json\n(.gitignore 移出 pirates.db 與時長側車)"]
    end

    subgraph P3["支柱 3：JSON 冷熱分片與去漂移 (Phase 3)"]
        C1["highlights 純分片模式\n(highlights_meta.json + highlights_YYYY.json)"]
        C2["player-clips 年度冷熱分片 + 穩定 ID\n(2024/2025 凍結唯讀，僅更新當季)"]
    end

    subgraph P4["支柱 4：CI 防線與選配瘦身 (Phase 4)"]
        D1["check_privacy_hygiene.py 體積閘道\n(禁追 DB/側車、>500KB 非白名單二進位)"]
        D2["GAS 15-30 分鐘 debounce\n達門檻再執行 git filter-repo"]
    end

    P1 --> P2 --> P3 --> P4
```

### 2.2 關鍵子決策對比表

#### 子決策 1：前端靜態 JSON 與 `gameday/*.html` 治理層級

| 評估維度 | 方案 A（採用）：Tier 1 年度冷熱分片留 Git | 方案 B（Tier 2 升級）：全數移出 Git，改於 `deploy-web.yml` 建置期產出 |
| :--- | :--- | :--- |
| **開發與測試體驗** | **優**（fresh clone 後 `cd web && npm test` 直接通過） | 中（需先裝 Python ＋ `state_store.py pull` ＋ 重建 JSON 才能跑前端測試） |
| **`.git` 年度增量** | **< 10–20 MB/年**（冷季凍結、熱季去漂移） | **< 2 MB/年**（僅剩程式碼與去敏 Manifest） |
| **CI 建置複雜度** | 低（`deploy-web.yml` 維持純 Node 零改動） | 中（`deploy-web.yml` 需安裝 Python 並串接 `state_store.py`） |
| **主要取捨** | 仍需保留近季 JSON 與 `gameday` HTML 於 Git | 放棄「前端純靜態開箱即測」與 GitHub 網頁直檢 JSON |

- **Tier 2 量化升級門檻**：當 `web/public/gameday/` 超過 **500 場或工作區 > 40 MB**，或 `web/public/data/` 總體積超過 **15 MB** 時，再啟動 Tier 2 遷移至 `deploy-web.yml` 建置期產出。

#### 子決策 2：`player-clips` 片段 `id` 去漂移策略

| 評估維度 | 方案 A（現況，棄用）：直接輸出 SQLite `AUTOINCREMENT id` | 方案 B（採用）：確定性複合鍵推導穩定 ID |
| :--- | :--- | :--- |
| **重匯穩定性** | **差**（實測每次 Track M 重匯產生 98–165 筆漂移） | **極高**（未異動場次之片段鍵位元 100% 不變） |
| **Git Delta 效率** | 低（同一場次多處字串偏移破壞 delta） | **優**（僅實質新增／校準之片段產生 diff） |
| **實作規則** | 無 | 由 `(match_id, video_id, clip_type, event_index)` 經確定性雜湊（如 `crc32`／截取 `sha1` 前 8–10 hex 轉整數或穩定字串）推導；前端僅作唯讀 key／React-free DOM `data-*` 屬性，先檢查 TypeScript 型別與 Vitest 測試相容性（若前端要求 `number`，採正整數雜湊並檢核無碰撞）。 |

#### 子決策 3：`highlights` 索引純分片切換策略

| 評估維度 | 方案 A（現況，棄用）：`--shard-mode auto` 且同時覆寫單體 | 方案 B（採用）：`--shard-mode always` 並停寫／移除單體追蹤 |
| :--- | :--- | :--- |
| **體積風險** | **高**（距 1,024 KB 黃燈僅差 ~12 KB，過線後變雙倍寫入 Git） | **低**（僅追蹤輕量 `highlights_meta.json` 與各季分片，冷季永遠 0 diff） |
| **前端相容性** | 原生支援 | `web/src/core/highlights-store.ts:1327-1395` **已實作優先載入 `highlights_meta.json`**，零額外風險 |
| **主要取捨** | 無需調整舊測試 | 需同步更新直接讀取 `public/data/highlights_index.json` 的離線腳本與測試斷言（如 `web/src/tests/highlights.test.ts:285`） |

---

## 3. 四大支柱技術規格

### 3.1 支柱 1（Phase 0）：立即止血幽靈提交與 Write-If-Changed

1. **全面導入「語意無異動即不寫檔（Write-If-Changed）」**（對齊 `src/export_pbp_review.py` 之 `_write_text_if_changed` 範式）：
   - **`src/export_json.py`**：匯出 `web/public/data/pirates.json` 前，讀取既有檔案並正規化排除 `meta.generated_at`、`meta.last_fetched_at`、`teams[].last_fetched_at`；若其餘內容 100% 相同，**跳過寫檔並保留原時間戳與 `mtime`**。
   - **`src/export_clips_json.py`**：匯出 `web/public/data/player-clips.json` 前，正規化排除 `meta.generated_at`；若內容相同，**跳過寫檔**。
   - **`src/youtube_sync.py:1112`**：寫出 `data/youtube_videos.json` 前，比對 `videos` 字典是否實質變更；無變更時**保留舊 `updated_at` 並不重寫檔案**。
   - **`src/parse.py:762`**：評估僅於球隊原始 HTML 內容雜湊實質變更（或相關資料列變動）時才更新 `teams.last_fetched_at`，避免重抓相同頁面時製造全隊時間戳噪音。
2. **修復 GitHub Actions 差異偵測與逐檔暫存**：
   - **`.github/workflows/update-data.yml`**：`_json_payload_changed()` 正規化時同步移除 `meta.last_fetched_at` 與 `teams[].last_fetched_at`。
   - **`.github/workflows/update-data.yml` 與 `sync-highlights.yml`**：提交前對 `pirates.json`、`player-clips.json`、`highlights_*.json`、`youtube_videos.json` 執行**逐檔語意判定**；無實質變動之檔案以 `git checkout -- <file>` 還原，嚴禁因他檔異動而連坐 `git add`。

### 3.2 支柱 2（Phase 1–2）：執行 ADR-01（DB 與大型側車卸載）

本支柱所有細部 API、Exit Code、Copy-on-Write 時序圖與回滾步驟均以 [IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md](IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md)（ADR-01）為權威規格。針對 2026-12-25 實測盤點，額外強制落實以下 4 項補強：

1. **補齊 ADR-01 遺漏引用清單**：`web/src/tests/local-clips-plugin.test.ts:104`（斷言改為 `data/pipeline_state.json`）、`scripts/sync_colab_outputs.py` 與 `tests/test_sync_colab_outputs.py`（改走 `state_store.py push`）、以及 `tools/player_reel/roster.py`、`scripts/export_match_links.py`、`scripts/download_match_audios.py`、`scripts/download_match_videos.py`（缺 DB 時提示 `python scripts/state_store.py pull`）。
2. **OneDrive / Windows 檔案鎖定防護**：因目前工作區位於 OneDrive 同步目錄內，`scripts/state_store.py` 暫存下載與解壓目錄必須建於系統 `%TEMP%`，覆寫 `data/pirates.db` 時對 `PermissionError`／`OSError` 實作最多 5 次指數退避重試（`0.2s, 0.4s, 0.8s, 1.6s, 1.6s`）。後續仍建議將工作目錄移出 OneDrive（如 `C:\dev\taichung-pirates-analytics-mwg`）。
3. **善用 Public Repo 零憑證拉取優勢**：實測遠端 Repo 為 **PUBLIC**，本機與 Colab 執行 `state_store.py pull` 可**零 Token 快速下載**；僅 `push` 需憑證（CI 使用 `GITHUB_TOKEN`，本機／Colab 使用 `GH_TOKEN` / `GITHUB_PAT`）。
4. **Shadow Mode → Cutover 兩階段切換**：先完成 `state_store.py` 與離線測試並雙寫觀察 2–3 次 CI 排程，再執行 `git rm --cached` 並以「全新空白目錄 `git clone` 冒煙測試」驗收。

### 3.3 支柱 3（Phase 3）：前端靜態 JSON 冷熱分片與去漂移

1. **`highlights_index` 正式切換純分片模式**：
   - 修改 `scripts/build_highlights_index.py:1669-1710`：
     - 預設改採 `--shard-mode always` 輸出 `highlights_meta.json`、`highlights_2025.json`（冷檔凍結）與 `highlights_2026.json`（熱檔）。
     - 修復雙寫陷阱：當分片啟用時**停止覆寫單體 `highlights_index.json`**（僅於顯式指定 `--shard-mode off` 時輸出單體）。
     - 各球季分片個別執行 Write-If-Changed；`generated_at` 統一由 `highlights_meta.json`（或各季自身最後比賽／異動時間）承載，確保 2025 舊分片永遠 **0 diff**。
   - 同步更新 `.github/workflows/sync-highlights.yml`、`build-player-reel.yml`、`scripts/check_privacy_hygiene.py` 與 `web/src/tests/highlights.test.ts`（相容純分片測試與保留 404 回退單元測試）。
   - 於 Phase 3 切換並確認所有測試與部署正常後，再 `git rm` 移除追蹤單體 `web/public/data/highlights_index.json`（並確認無外部連結直接依賴該單體 URL）。
2. **`player-clips` 年度冷熱分片 ＋ 消除 SQLite `id` 漂移**：
   - **穩定 ID**：修改 `src/export_clips_json.py:156-170`，以 `(match_id, video_id, clip_type, event_index)` 推導確定性穩定 ID 取代 SQLite `AUTOINCREMENT id`；確認無碰撞且與前端 `PlayerClipItem` 型別相容。
   - **年度分片 Schema**（對齊 `highlights` 分片設計）：
     - `web/public/data/player-clips-meta.json`（輕量索引：schema 版本、各季檔名、球員與場次總計數、每位球員具備片段的年份清單與各類片段總數）。
     - `web/public/data/player-clips-2024.json`（~141 KB，永久凍結）
     - `web/public/data/player-clips-2025.json`（~1.50 MB，永久凍結）
     - `web/public/data/player-clips-2026.json`（~2.50 MB，僅當季異動；跨入 2027 後 2026 自動轉冷）
   - **前端適配（遵循 `AGENTS.md` MWG 優先原則）**：更新 `web/src/main.ts` 與相關資料載入模組，優先載入 `player-clips-meta.json` 並按需／併發載入年份分片；若 `meta` 回傳 404 則優雅回退舊版 `player-clips.json`，確保向後相容與零後端純靜態部署。
   - 同步更新 `src/export_clips_json.py`、`.github/workflows/update-data.yml`、`sync-highlights.yml`、`web/vite-plugin-local-clips.ts`、`web/src/tests/stats.test.ts` 與 `web/src/tests/local-clips-plugin.test.ts`。

### 3.4 支柱 4（Phase 4）：CI 防膨脹閘道、同步節流與選配歷史瘦身

1. **擴充 `scripts/check_privacy_hygiene.py` 成為「隱私 ＋ 體積雙重閘道」**：
   - Phase 2 切換後，將 `data/pirates.db`、`data/pirates.db-wal`、`data/pirates.db-shm`、`data/segment_durations_manifest.json` 納入 `FORBIDDEN_GIT_EXACT`（若誤 `git add -f`，CI 直接 Exit 1 阻斷）。
   - 新增 **二進位與單檔體積檢查**：針對 `git ls-files` 清單，阻斷非白名單且超過 **500 KB** 之二進位副檔名（`.db`, `.sqlite`, `.sqlite3`, `.zip`, `.mp4`, `.mov`, `.mp3`, `.wav`, `.png`, `.jpg`）；檢視既有 `gemini_skills/baseball-pa-highlight-clipper-gemini-vm.zip`（100 KB）是否改為純文字原始碼追蹤。
   - 新增 **儲存庫健康摘要**：支援輸出指標（已追蹤檔案總體積、當月自動化 commit 數、遠端 Repo Size 警示）至 `GITHUB_STEP_SUMMARY`（達遠端 400 MB 黃燈、500 MB 紅燈告警）。
2. **GAS 觸發節流（Debounce）**：
   - 於 `scripts/gas/` 內之 `sync-highlights` 事件觸發腳本加入 **15–30 分鐘合併觸發窗口**（搭配 `sync-highlights.yml` 既有 `max_uploads=25` 與 `data-pipeline` concurrency），避免短時間內多支精華陸續上傳時產生連續單支微提交與多次 Pages 重部署。
3. **本機散落物件安全壓縮（無害、隨時可執行）**：
   ```powershell
   # 僅重新封裝與壓縮本機 .git 物件，不改寫 commit SHA、不影響遠端
   git gc --aggressive --prune=now
   git count-objects -vH
   ```
4. **選配歷史瘦身 Runbook（嚴格依量化門檻觸發，不與 Phase 0–3 耦合）**：
   - **觸發門檻**：`git count-objects -vH` 顯示 `size-pack` 超過 **500–800 MB**，或 GitHub Actions `actions/checkout` 耗時超過 **45 秒**。
   - **標準步驟**：
     1. 於外部磁碟建立裸庫冷備份：`git clone --mirror https://github.com/chinlinkao/taichung-pirates-analytics-mwg.git pirates-backup.git`。
     2. 執行 `git filter-repo --invert-paths --path data/pirates.db --path data/segment_durations_manifest.json`（若單體 `highlights_index.json` 與 `player-clips.json` 已移出亦可視需要納入）。
     3. 在隔離驗證庫確認 `HEAD` 樹內容一致與測試全綠後，才執行 `git push --force-with-lease`。
     4. 通知並重新 clone 所有本機、Colab 與快取環境。

---

## 4. 全專案異動檔案總覽（依 Phase 分組）

| 階段 | 動作 | 檔案路徑 | 變更職責 |
| :---: | :---: | :--- | :--- |
| **Phase 0** | [修改] | `src/export_json.py` | 寫出 `pirates.json` 前排除時間戳欄位執行 Write-If-Changed |
| **Phase 0** | [修改] | `src/export_clips_json.py` | 寫出 `player-clips.json` 前排除 `meta.generated_at` 執行 Write-If-Changed |
| **Phase 0** | [修改] | `src/youtube_sync.py` | 寫出 `youtube_videos.json` 前比對 `videos` 內容，無變動保留舊 `updated_at` |
| **Phase 0** | [修改] | `src/parse.py` | 避免僅檔案 `mtime` 變動導致 `teams.last_fetched_at` 全隊刷新 |
| **Phase 0** | [修改] | `.github/workflows/update-data.yml` | 正規化排除 `last_fetched_at`；逐檔語意判定後才 `git add` |
| **Phase 0** | [修改] | `.github/workflows/sync-highlights.yml` | 逐檔語意判定，還原僅時間戳變動之 `player-clips.json` 等檔案 |
| **Phase 1–2** | [新增/修改] | 詳見 [ADR-01 第 4.4 節](IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md#44-專案異動檔案總覽) | `scripts/state_store.py`、`data/pipeline_state.json`、`tests/test_state_store.py` 及所有 DB／側車消費端（含已補列之 `local-clips-plugin.test.ts`、`sync_colab_outputs.py` 等） |
| **Phase 3** | [修改] | `scripts/build_highlights_index.py` | 預設 `--shard-mode always`，修復雙寫陷阱（分片時停寫單體），冷季 Write-If-Changed |
| **Phase 3** | [修改] | `src/export_clips_json.py` | 穩定複合鍵 ID 去漂移 ＋ 產出 `player-clips-meta.json` 與年度分片 |
| **Phase 3** | [修改] | `web/src/main.ts`（及相關 clips store） | 優先讀取 `player-clips-meta.json`＋分片，保留單體 404 優雅回退 |
| **Phase 3** | [修改] | `web/src/tests/highlights.test.ts`、`stats.test.ts`、`local-clips-plugin.test.ts`、`web/vite-plugin-local-clips.ts` | 對齊純分片路徑與穩定 ID 契約 |
| **Phase 3** | [修改] | `.github/workflows/sync-highlights.yml`、`update-data.yml`、`build-player-reel.yml` | 暫存白名單改為分片檔，停追單體 `highlights_index.json` / `player-clips.json` |
| **Phase 4** | [修改] | `scripts/check_privacy_hygiene.py` | 擴充禁追黑名單、`>500 KB` 非白名單二進位阻斷、`GITHUB_STEP_SUMMARY` 體積健康指標 |
| **Phase 4** | [修改] | `scripts/gas/*.gs`（依實際檔案） | 加入 15–30 分鐘 debounce 觸發合併窗口 |
| **Phase 4** | [檢視] | `gemini_skills/baseball-pa-highlight-clipper-gemini-vm.zip` | 評估改以純文字原始碼追蹤取代二進位 zip |
| **Phase 4** | [修改] | `AGENTS.md`、`ARCHITECTURE.md`、`PROJECT_FILES.md`、`README.md` | 同步更新架構說明與檔案清單 |

---

## 5. 失效模式對照表（FMEA）與回滾 SOP

### 5.1 失效模式與防禦

| 失效情境 | 潛在風險 | 強制防禦機制 |
| :--- | :--- | :--- |
| **Write-If-Changed 誤判導致漏更新** | 新數據未寫入靜態 JSON | 僅排除明確列舉之純時間戳欄位（`generated_at`、`last_fetched_at`、`updated_at`）；任何業務欄位增刪皆視為異動，並補單元測試驗證。 |
| **穩定 ID 雜湊碰撞** | 前端列表 key 重複或影片配對錯誤 | 以 `(match_id, video_id, clip_type, event_index)` 推導，匯出時強制執行 `len(set(ids)) == len(ids)` 唯一性斷言，碰撞即中止。 |
| **停寫單體 `highlights_index.json` 後舊測試或書籤失效** | 離線腳本或外部讀取 404 | `highlights-store.ts` 已原生支援 `highlights_meta.json`；切換前全庫 `git grep highlights_index\.json` 清點並更新所有引用與測試。 |
| **年度分片切換期間前端快取不一致** | 舊 `meta` 指向已刪除分片 | 保留相容回退機制；`deploy-pages` 與 `git commit` 綁定同一 `new_sha` 原子發布。 |
| **體積閘道誤殺正常公開 JSON** | 合法文字分片遭 CI 阻斷 | 二進位副檔名黑名單與純文字分片分流檢查（`highlights_*.json` 繼續沿用既有 1,024 KB 黃燈 / 2,048 KB 紅燈雙層閘道）。 |
| **`git filter-repo` 操作失誤** | 遺失歷史紀錄 | 嚴格要求先建立 `git clone --mirror` 外部冷備份，且僅於量化門檻觸發後執行。 |

### 5.2 分階段回滾 SOP
- **Phase 0 回滾**：直接 `git revert <Phase0_Commit>`；匯出邏輯即刻恢復無條件覆寫，無資料損失風險。
- **Phase 1–2 回滾**：依 [ADR-01 第 8 節緊急回滾 SOP](IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md#8-緊急回滾-soprollback-playbook) 執行（單版 DB 退回使用 `state_store.py rollback`；架構級回復使用 `git revert <Phase2_Cutover_Commit>` ＋ `git add -f`）。
- **Phase 3 回滾**：
  - `highlights`：`scripts/build_highlights_index.py --shard-mode off` 可立即重建單體 `highlights_index.json`；前端 `highlights-store.ts` 原生支援自動回退。
  - `player-clips`：`git revert <Phase3_Commit>` 並重跑 `src/export_clips_json.py`；前端保留單體回退路徑，切換期間零停機。
- **Phase 4 回滾**：`check_privacy_hygiene.py` 新增規則若遇誤判，調整白名單常數即可解除；若曾執行 `git filter-repo`，由外部 `pirates-backup.git` 鏡像備份無損還原。

---

## 6. 分階段實施路線圖、量化效益與強制驗證閘道

### 6.1 分階段路線圖

| 階段 | 範圍 | 預估工期 | 驗收標準（DoD） |
| :---: | :--- | :---: | :--- |
| **Phase 0（立即止血）** | 支柱 1：修復 `last_fetched_at` 幽靈提交、3 支匯出腳本 Write-If-Changed、Workflow 逐檔暫存 | 0.5 天 | 無新賽果時連跑兩次 `run_pipeline.py --auto-current` ＋ `export_*`，`git status` 為 **0 變更**。 |
| **Phase 1（ADR-01 雙寫）** | 實作 `scripts/state_store.py`＋`tests/test_state_store.py`＋OneDrive 鎖定重試＋CI Shadow Mode | 2 天 | `pytest tests/test_state_store.py` 全綠；空白目錄 `state_store.py pull` 通過 `src/verify.py`；CI 雙寫連續成功 ≥ 2 次。 |
| **Phase 2（ADR-01 切換）** | `git rm --cached` 移出 DB 與側車檔、更新 `.gitignore` 與全端點消費腳本＋測試 | 2 天 | `git ls-files data/pirates.db data/segment_durations_manifest.json` 為空；全新目錄 `git clone` → `pull` → 全驗證全綠；自動提交 diff 無 > 100 KB 二進位檔。 |
| **Phase 3（JSON 分片）** | `highlights` 純分片（停寫單體）＋ `player-clips` 年度分片與穩定 ID ＋ 前端載入適配 | 2 天 | 僅新增 1 場 2026 比賽時，2024/2025 分片檔案 `git diff` 為空；`player-clips` 重匯 ID 漂移數為 **0**；前端全套閘道全綠。 |
| **Phase 4（長期防線與選配瘦身）** | `check_privacy_hygiene.py` 體積防線、GAS debounce、本機 `git gc`、達門檻時 `git filter-repo` | 0.5 天（瘦身按需） | 故意暫存 600 KB 測試二進位檔或 `data/pirates.db` 時 `check_privacy_hygiene.py` 必回傳 Exit 1。 |

### 6.2 量化效益預估（實施前後對比）

| 指標 | 現況（未治理） | Phase 0 後（止血） | Phase 0–2 後（ADR-01） | Phase 0–4 全面完成 |
| :--- | :---: | :---: | :---: | :---: |
| **每月自動化 Commit 數** | ~143 次/月 | **~50–65 次/月**（-58%） | ~50–65 次/月 | **~30–45 次/月**（-70%） |
| **單次自動同步平均 `.git` 淨增量** | ~370–480 KB | ~370 KB（次數大減） | ~100–120 KB | **< 15–25 KB**（-94%） |
| **預估年度 `.git` 新增體積** | **~600–850 MB/年** | ~220–280 MB/年 | ~60–90 MB/年 | **< 10–20 MB/年（降幅 > 96%）** |
| **額外雲端費用 / 新帳號** | 0 元 / 0 個 | 0 元 / 0 個 | **0 元 / 0 個** | **0 元 / 0 個** |
| **前端純靜態部署與 `npm test`** | 正常 | 正常 | 正常 | **更優（冷熱分片加速首屏）** |

### 6.3 強制驗證閘道（對齊 `AGENTS.md`）

每次完成任一 Phase 施工後，必須執行並通過對應檢查：

```powershell
# 1. Python 後端解析、匯出與核心驗證閘道
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
.venv\Scripts\python.exe src/export_clips_json.py
.venv\Scripts\python.exe scripts/build_highlights_index.py --offline-public-only
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py

# 2. 相關後端與自動化契約測試
.venv\Scripts\python.exe -m pytest tests/test_phase3_automation.py tests/test_phase3_scale.py tests/test_highlights_sync.py tests/test_cloud_clips_update.py tests/test_sync_colab_outputs.py

# 3. 冪等性驗證（Phase 0 必測：連續兩次匯出應為 0 diff）
git status --short

# 4. 前端型別、Vitest 測試、正式建置與 MWG 合規掃描（異動 web/ 時必跑）
cd web
npm run typecheck
npm test
npm run build
cd ..
npx modern-web-guidance@latest legacy-scan ./web/src
```
