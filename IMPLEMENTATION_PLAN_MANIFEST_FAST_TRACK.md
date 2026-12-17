# 「Manifest 免三軌快速通道（Track M）」實行計畫 (IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md)

> **更新日期**：2026-12-17  
> **適用環境**：Python 3.11+（後端管線）＋ Google Drive API v3 ＋ Vanilla TypeScript / Vite（`web/` 前端）＋ GitHub Actions / Modal  
> **核心目標**：利用每場比賽 `highlights/` 子資料夾下的 `pa_clips_manifest.json`（涵蓋攻守雙方所有半局），於 `src/highlights_sync.py` 透過 Google Drive API v3 自動將其增量抓回本地快取 `data/gemini_manifests/{video_id}.json`，並在 `src/clips_pipeline.py` 新增 **Track M（Manifest 快速通道）**，直接結合官網逐打席事件建出全場「打擊／投球／守備」影片片段，**完全跳過軌道 A（Scorebug OCR）、軌道 B（Whisper ASR）與軌道 C（VLM）**；尚未具備完整 Manifest 的場次則無縫回退既有三軌管線。

---

## 一、背景與已確認需求

1. **Manifest 涵蓋範圍已確認**：每場比賽之 `pa_clips_manifest.json` 皆包含「**攻守雙方所有半局**」（海盜進攻半局與海盜守備／對手進攻半局），因此可單憑 Manifest ＋ 官網 HTML 文字紀錄同時產出三類片段：
   - **打擊 (`batting`)**：海盜進攻半局之各打席開始秒數；
   - **守備 (`fielding`)**：海盜守備半局之打席附帶守備（刺殺／接殺／傳球，共用該對手打席之 `event_index`）與非打席守備（`non_pa_event_anchors`，如盜壘阻殺、牽制、本壘觸殺）；
   - **投球 (`pitching`)**：海盜守備半局之先發與中繼登板（stint）時間。
2. **Google Drive API 自動快取同步已確認**：在 `src/highlights_sync.py` 掃描 Google Drive `highlights` 來源資料夾（含本機 `--local-dir` 雙用模式）時，同步透過 Google Drive API v3 將各場子資料夾下的 `pa_clips_manifest.json` 增量下載至本地快取 `data/gemini_manifests/{video_id}.json`。
3. **既有架構與不變量保護**：
   - 保留既有三軌備援：無 Manifest、半局缺漏或舊版格式缺 `official_batter` 且打席數不符之場次，自動安全回退既有軌道 A → B → C。
   - 嚴禁改動 `src/clips_scorebug.py` 前置緩衝常數（`PRE_ROLL_PA_SEC = 5`、`PRE_ROLL_PITCH_SEC = 5`、`PRE_ROLL_FIELD_SEC = 12`）。
   - `data/player_clip_overrides.csv` 永遠保持最高優先級，純人工微調絕不被 Track M 覆蓋。
   - 嚴格遵守 `player_uid` 歸戶，並從排行榜、球員名單與片段匯出排除 `coach_pitch_888`。

---

## 二、需使用者確認之設計決策（User Review Required）

> [!IMPORTANT]
> **決策 1：`data/gemini_manifests/` 是否納入 Git 版本控制？**
> - **建議方案（本計畫預設）**：納入 Git 追蹤（比照 `data/highlight_videos.json`，不加入 `.gitignore`）。單場 `pa_clips_manifest.json` 僅約 10~30 KB 且只含遮罩姓名（無未遮罩個資）。納入 Git 後，`sync-highlights.yml` 每次自動拉回新 Manifest 並提交至 `main`，本機、GitHub Actions 與 Modal 雲端皆可完全離線直接讀取。
> - **替代方案**：將 `data/gemini_manifests/` 加入 `.gitignore`，僅由 Google Drive 與 Modal Volume 同步。

> [!IMPORTANT]
> **決策 2：`sync-highlights.yml` 抓到新 Manifest 後是否僅同步快取，或直接於 GitHub Actions 產出片段？**
> - **建議方案（本計畫預設）**：**階段一**先由 `.github/workflows/sync-highlights.yml` 負責同步 `data/gemini_manifests/` 並提交至 `main`；片段建置維持由 `src/clips_pipeline.py`（本機或每日／手動雲端排程）執行，避免在 `sync-highlights.yml` 額外安裝 `httpx` / `beautifulsoup4` / `lxml` 並同時改動 `player-clips.json` 造成工作流職責耦合。
> - **可選延伸**：若希望「Google Drive 放入 `pa_clips_manifest.json` 後 3 小時內免開 Modal GPU、直接在 GitHub Actions 自動更新 `player-clips.json` 與 Gameday 網頁」，可在確認後於 `sync-highlights.yml` 追加離線快速通道步驟。

---

## 三、整體系統架構與資料流

```mermaid
flowchart TD
    GD["Google Drive highlights/ 資料夾\n(含各場 .mp4 與 pa_clips_manifest.json)"]
    HS["src/highlights_sync.py\n(Drive API / Local 雙用增量同步)"]
    MC["data/gemini_manifests/\n{video_id}.json + manifest_index.json"]
    ME["src/match_events.py\n官網單場 HTML 解析 (player_uid / match_events)"]
    ROUTER{"src/clips_pipeline.py\nTrack M 資格分流\n(全場具事件半局皆覆蓋?)"}
    TM["Track M: src/clips_manifest.py\n直建 batting / pitching / fielding\n(完全跳過 OCR / ASR / VLM)"]
    TABC["傳統三軌備援\n軌道 A Scorebug -> 軌道 B ASR -> 軌道 C VLM"]
    POST["共用後處理閘道\n單調性淨化 -> player_clip_overrides.csv -> SQLite"]
    EXP["src/export_clips_json.py & src/export_pbp_review.py\nplayer-clips.json + Gameday HTML"]
    WEB["web/ 前端第五頁籤\n顯示 gemini_manifest 精準徽章 ✦"]

    GD -->|精華影片上傳 YouTube| HS
    GD -->|增量下載 JSON| HS
    HS --> MC
    ME --> ROUTER
    MC --> ROUTER
    ROUTER -->|是: 100% 半局覆蓋| TM
    ROUTER -->|否: 無檔或半局缺漏| TABC
    TM --> POST
    TABC --> POST
    POST --> EXP
    EXP --> WEB
```

---

## 四、分元件詳細技術設計（Proposed Changes）

### 元件 1：共用 Manifest 解析與 Track M 直建引擎（核心模組）

#### [NEW] `src/clips_manifest.py`

建立獨立的 Track M 模組，負責快取讀取、資格判定與單場三類片段時間軸直建：

1. **快取常數與讀取**：
   - `DEFAULT_MANIFEST_CACHE_DIR = Path("data/gemini_manifests")`
   - `DEFAULT_MANIFEST_INDEX_PATH = DEFAULT_MANIFEST_CACHE_DIR / "manifest_index.json"`
   - `MANIFEST_FIELD_PRE_ROLL_SEC = 5`（守備對齊決勝球前 5 秒，與既有 `import_gemini_manifest.py` 實測一致；不修改 `clips_scorebug.py` 之 `PRE_ROLL_FIELD_SEC = 12`）
   - `MANIFEST_PITCH_PRE_ROLL_SEC = 5`、`MANIFEST_PITCH_FALLBACK_PRE_ROLL_SEC = 10`
   - `load_manifest_cache_by_video_id(manifest_dir: Path = DEFAULT_MANIFEST_CACHE_DIR) -> dict[str, tuple[Path, dict[str, Any]]]`：掃描 `manifest_dir/*.json`（略過 `manifest_index.json` 與隱藏暫存檔），優先以 `extract_youtube_video_id(payload.get("source", ""))`（若缺失則回退檔名 stem 之 11 碼 ID）建立 `video_id -> (path, payload)` 映射。
2. **抽離共用純函式**（避免與 `import_gemini_manifest.py` 邏輯分叉）：
   - `extract_youtube_video_id(source: str) -> Optional[str]`
   - `normalize_half_label(label: str) -> Optional[tuple[int, str]]`
   - `align_pa_sequence_with_batters(m_clips, db_pas) -> list[tuple[int, int]]`
   - `match_non_pa_event(anchor_text, half_events, used_event_indices) -> Optional[dict[str, Any]]`
3. **場次適用資格檢查 `check_game_manifest_eligibility(game, manifests_by_vid)`**：
   - 輸入單場 `game`（來自 `match_events.fetch_and_parse_matches()`）與 `manifests_by_vid`。
   - 原生支援單場單影片與多段影片（Part 1 / Part 2）：針對 `game["youtube_videos"]` 中每支命中 `manifests_by_vid` 的影片，整理其涵蓋的 `(inning, half_side)` 清單。
   - **嚴格通過條件**：
     1. 至少有 1 支關聯影片命中 Manifest；
     2. 該場所有具實質事件（至少含 1 個 PA、投球或守備事件）的半局，皆在 Manifest 聯集中有對應資料；
     3. 每個含 PA 的半局皆至少成功對齊 1 個 PA（防止舊版缺 `official_batter` 且打席數不符時造成整半局錯位）；
     4. 若多支影片重複涵蓋同一半局，依 `youtube_videos` 順序或 PA 配對數較多者優先並記錄警示。
   - 不符條件時回傳 `(False, reason)`，讓上層 `clips_pipeline.py` 安全回退既有三軌管線。
4. **單場三類片段直建 `align_game_from_manifests(game, manifests_by_vid)`**：
   - **Step A — 建構逐半局與逐事件時間表 (`ev_time_map` & `half_time_map`)**：
     - 依 `(inning, half_side)` 對應 `game["half_innings"]` 與各影片之 Manifest `clips` / `non_pa_event_anchors`。
     - 對每半局官網 `pa` 清單執行 `align_pa_sequence_with_batters`（若為舊版無 `official_batter` 且長度一致則順序配對）：
       - **已配對 PA**：
         - `pa_enter_sec = float(mc["batter_enter_sec"])`（若無為 `None`）
         - `clip_start_sec = float(mc["clip_start_sec"])`、`clip_end_sec = float(mc.get("clip_end_sec") or clip_start_sec)`
         - `batting_start_sec = max(0, int(round(pa_enter_sec)))`（若無 `pa_enter_sec` 則 `max(0, int(round(clip_start_sec)) - PRE_ROLL_PA_SEC)`）
         - `fielding_start_sec = max(0, int(round(clip_start_sec)) - MANIFEST_FIELD_PRE_ROLL_SEC)`
         - 標記 `align_method = "gemini_manifest"`、`confidence = "high"`。
       - **同半局漏切 PA（未配對容錯）**：
         - 以同半局最近左／右已配對 PA 夾擠線性內插（位於首／末錨點外側時以固定步距 25s 推估），標記 `align_method = "gemini_manifest_interp"`、`confidence = "medium"`。
     - 對每半局非 PA 事件（`runner` / `pitch_change` / `sub` / `other`）：
       - 優先以 `match_non_pa_event` 匹配 `non_pa_event_anchors`：命中時 `fielding_start_sec = max(0, int(round(anchor_start)) - MANIFEST_FIELD_PRE_ROLL_SEC)`，`gemini_manifest` / `high`。
       - 未命中者依 `event_index` 在同半局前後已定位 PA 之間夾擠內插，`gemini_manifest_interp` / `medium`。
     - 計算並填入 `half_start_sec`（該半局最小起始秒數）與 `half_end_sec`（最大結束秒數），供後續單調性淨化與邊界檢核使用。
   - **Step B — 組裝全場所有海盜球員片段（嚴格對齊 `player_video_clips` 欄位）**：
     - **1. 打擊 (`batting`)**：查 `ev_time_map[(hlabel, event_index)]`，寫入 `batting_start_sec`，並保留 `runner_notes` 串接至 `event_detail`。
     - **2. 投球 (`pitching`)**：遍歷 `p_data["pitching_stints"]`：
       - 若 `start_event_index` 直接命中 `non_pa_event_anchors` 之換投錨點：`start_sec = max(0, int(round(anchor_start)) - MANIFEST_PITCH_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）。
       - 否則若 `st_idx <= 1`（半局首位先發）：找該守備半局第 1 個對手 PA `first_pa`：
         - 有 `batter_enter_sec`：`max(0, int(round(first_pa.pa_enter_sec)) - MANIFEST_PITCH_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）；
         - 無 `batter_enter_sec`：`max(0, int(round(first_pa.clip_start_sec)) - MANIFEST_PITCH_FALLBACK_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）。
       - 否則（`st_idx > 1`，半局中繼換投）：找換投前最後對手 PA `prev_pa` 與新投手首位對手 PA `next_pa`：
         - 若 `next_pa` 具 `batter_enter_sec`：取 `max(prev_end, int(round(next_pa.pa_enter_sec)) - MANIFEST_PITCH_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）；
         - 若僅具 `prev_pa` 與 `next_pa` 區間：夾擠於 `[prev_end + 5, next_clip_start - 5]`（`gemini_manifest_interp` / `medium`）；
         - 僅有 `prev_pa`：`int(round(prev_pa.clip_end_sec)) + 15`（`gemini_manifest_interp` / `medium`）。
       - `label_short`（`先發・對N打席` / `登板・對N打席`）與 `event_detail` 格式與 `clips_scorebug.py` 完全一致。
     - **3. 守備 (`fielding`)**：遍歷 `p_data["fielding_plays"]`，查 `ev_time_map[(hlabel, event_index)]`，寫入 `fielding_start_sec` 與 `label_short = f"[{fp['position']}] {fp['role']}"`。
   - **Step C — 排除 `coach_pitch_888`**（雙重保險，與 `match_events.py` 一致）。

#### [MODIFY] `src/import_gemini_manifest.py`

- 將 `extract_youtube_video_id`、`normalize_half_label`、`_align_pa_sequence_with_batters`、`_match_non_pa_event` 改為從 `src/clips_manifest.py` 匯入並保留原函式名稱別名，確保既有測試 `tests/test_import_gemini_manifest.py` 與事後校準 CLI 工具 100% 向後相容。

---

### 元件 2：Google Drive API 自動增量拉取 `pa_clips_manifest.json` 至本地快取

#### [MODIFY] `src/highlights_sync.py`

目前 `list_drive_highlight_files()` 與 `list_local_highlight_files()` 僅列舉影片副檔名並略過 `.json`。本次擴充 Manifest 增量快取同步功能：

1. **掃描欄位與清單函式**：
   - 新增常數：`MANIFEST_FILE_NAMES = {"pa_clips_manifest.json"}`、`DEFAULT_MANIFEST_CACHE_DIR = Path("data/gemini_manifests")`。
   - 更新 `_list_drive_children()` 查詢欄位：於 `fields` 補上 `md5Checksum`（`files(id, name, mimeType, size, parents, createdTime, modifiedTime, md5Checksum)`），達成零下載變更偵測。
   - 新增 `list_drive_manifest_files(drive_service, folder_id, subfolder_name=None)`：掃描根目錄與非 `IGNORED_SUBFOLDER_NAMES` 子資料夾下檔名為 `pa_clips_manifest.json`（不分大小寫）的項目。即使某場 `.mp4` 已上傳並移入 `uploaded/`，留於母資料夾的 `pa_clips_manifest.json` 仍可正常掃描同步，且**絕不移動或刪除**雲端 JSON。
   - 新增 `list_local_manifest_files(local_dir, scan_subfolders=False)`：對應本機掛載目錄模式。
2. **新增增量同步函式 `sync_gemini_manifests(...)`**：
   - 維護 `data/gemini_manifests/manifest_index.json`（以 `drive_file_id` 為主鍵紀錄 `md5_checksum`、`modified_time`、`size_bytes`、`video_id`、`parent_folder_name`、`synced_at`）。
   - **增量去重跳過**：若 `drive_file_id` 已在索引中、`md5_checksum`（或 `modified_time` ＋ `size_bytes`）未異動，且本地 `data/gemini_manifests/{video_id}.json` 存在 → 直接標記 `unchanged` 跳過，零額外下載流量。
   - **下載、解析與原子寫入**：
     - `dry_run=True` 時僅輸出預覽，不下載不寫檔。
     - 下載後以 UTF-8 解析 JSON，檢查結構含 `clips` 清單；萃取 `video_id`（優先 `extract_youtube_video_id(payload.get("source", ""))`，缺失時以上層資料夾名稱呼叫 `parse_highlight_filename()` 擷取 `source_video_ids` 作為備援；無法解析 11 碼 `video_id` 時印 `[WARN]` 安全略過）。
     - 若雲端重複存在同一 `video_id` 之 Manifest，依較新 `modified_time` 勝出並印警告。
     - 以原子替換（`.tmp.{pid}` ＋ `os.replace`）寫入 `data/gemini_manifests/{video_id}.json` 及 `manifest_index.json`。
3. **整合至 `sync_highlights()` 與 CLI**：
   - `sync_highlights()` 新增參數：`sync_manifests: bool = True`、`manifests_only: bool = False`、`manifest_cache_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR`。
   - 執行順序：先執行 `sync_gemini_manifests()`（不消耗 YouTube 配額，即使後續影片上傳遇 HTTP 403 `quotaExceeded` 仍確保所有 Manifest 已安全同步），再依 `manifests_only` 決定是否進入影片上傳流程。
   - 新增 CLI 參數：`--no-manifests`、`--manifests-only`、`--manifest-cache-dir`；在 `--manifests-only` 模式下無須 `YOUTUBE_REFRESH_TOKEN` 即可獨立執行。

---

### 元件 3：整合至主影片片段管線與三軌防退化保護

#### [MODIFY] `src/clips_pipeline.py`

1. **新增參數與 CLI 選項**：
   - `run_clips_pipeline()` 新增 `manifest_mode: str = "auto"`（`"auto" | "only" | "off"`）與 `manifest_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR`。
   - CLI 新增 `--manifest-mode`（預設 `auto`）與 `--manifest-dir`。
2. **Step 1.5：Track M 分流邏輯（關鍵免三軌跳過）**：
   ```python
   manifest_games: list[dict[str, Any]] = []
   fallback_games: list[dict[str, Any]] = []
   manifests_by_vid = (
       load_manifest_cache_by_video_id(Path(manifest_dir))
       if manifest_mode != "off"
       else {}
   )
   for g in games:
       ok, reason = check_game_manifest_eligibility(g, manifests_by_vid)
       if ok:
           manifest_games.append(g)
       elif manifest_mode == "only":
           print(f"  [SKIP] match_id={g['match_id']} 未達 Manifest 快速通道資格 ({reason})")
       else:
           fallback_games.append(g)
   ```
   - `manifest_games` 直接呼叫 `align_game_from_manifests(g, manifests_by_vid)` 填入 `clips_by_match[mid]`。
   - **僅當 `fallback_games` 非空時**，才執行軌道 A（`ensure_scorebug_scans`、`align_game_all_players`）、軌道 B-0／B（`_load_or_prepare_zero_scorebug_transcripts`、`refine_clips_with_asr`）與軌道 C（`refine_clips_with_vlm_fallback`）。
   - 當 `len(fallback_games) == 0` 時，直接跳過 OCR、Whisper 模型載入、影音下載與 VLM API 呼叫，秒數級完成。
3. **單調性淨化與入庫防退化規則更新**：
   - `_sanitize_match_clips_monotonicity`：
     - Stage 2 `_DEFENSE_METHOD_WEIGHTS` 新增 `"gemini_manifest": 150`（高於 `"dual_track": 100`，低於 `"manual_override": 10000`）與 `"gemini_manifest_interp": 35`。
     - Stage 3a / 3b 相鄰防堆疊微調：跳過 `align_method == "gemini_manifest"`，避免改寫 Manifest 精準起點。
   - `store_player_clips_to_db`：
     - 新結果為 `gemini_manifest` 且既有 DB 非 `manual`/`manual_override` 時，允許直接升級覆寫舊三軌結果（即使既有信心度為 `high`）。
     - 既有 DB 為 `gemini_manifest` 且新結果為傳統三軌（非人工）且 `preserve_higher_confidence=True` 時，禁止被三軌覆寫降級。

#### [MODIFY] `src/clips_vlm_fallback.py` & `src/clips_asr.py`

- `src/clips_vlm_fallback.py`：`PROTECTED_ALIGN_METHODS` 新增 `"gemini_manifest"`，確保 VLM 永遠不得覆寫 Track M 錨點。
- `src/clips_asr.py`：在保護錨點跳過判斷中納入 `"gemini_manifest"`。

#### [MODIFY] `src/export_clips_json.py` & `src/export_pbp_review.py`

- `src/export_clips_json.py`：於 `meta.counts` 新增 `manifest_clips`（計算 `align_method == "gemini_manifest"` 筆數），並於匯出摘要日誌一併印出。
- `src/export_pbp_review.py`：Gameday 膠囊星標條件更新為 `star = " ✦" if method in ("dual_track", "gemini_manifest") else ""`。

---

### 元件 4：前後端資料契約同步（`web/`）

嚴格遵守 `player-clips-pipeline` 技能規範「前後端型別同步契約」：

#### [MODIFY] `web/src/types/data.ts`

```diff
 export type ClipAlignMethod =
+  | "gemini_manifest"
+  | "gemini_manifest_interp"
   | "dual_track"
   | "dual_track_bracket"
```

並於 `PlayerClipsDataset["meta"]["counts"]` 新增選填欄位 `manifest_clips?: number;`。

#### [MODIFY] `web/src/views/player-clips.ts`

1. `formatConfidenceTitle(clip)` 補上：
   - `"gemini_manifest"` → `"Gemini 逐打席精華時間軸精準鎖定"`
   - `"gemini_manifest_interp"` → `"Gemini 精華鄰近打席時間推算"`
2. `renderClipListCell()`：將 `clip.align_method === "gemini_manifest"` 納入 `.clip-pill--dual` 高精度樣式與 `✦` 星標顯示。
3. 球員摘要高精度片段計數同步納入 `"gemini_manifest"`。

---

### 元件 5：自動化工作流與雲端省費守門整合

#### [MODIFY] `.github/workflows/sync-highlights.yml`

1. `workflow_dispatch` 新增選填輸入 `manifests_only`（boolean，預設 `false`），可一鍵僅同步雲端 `pa_clips_manifest.json` 而不觸發影片上傳。
2. 於 `detect` 與 `commit` 步驟將 `data/gemini_manifests/` 納入變更偵測與 `git add`（依「決策 1」確認後套用）。

#### [MODIFY] `scripts/modal_clips_scheduler.py` & `scripts/cloud_clips_update.py`

1. `modal_clips_scheduler.py` 階段一 CPU 守門檢核：若某待處理場次的所有關聯影片皆已有 `data/gemini_manifests/{video_id}.json`，標記為「Manifest 免 GPU 場次」— 不需下載該場 Muse MP4；若整批皆命中 Manifest，可直接在 CPU 完成建置與推送而免啟動 L4 GPU。
2. `cloud_clips_update.py`：支援透傳 `--manifest-mode`（預設 `auto`）至 `src/clips_pipeline.py`，並於無需影片下載的 Manifest 場次豁免本地 MP4 存在性檢查。

---

## 五、預計新增與修改檔案總表

| 動作 | 檔案路徑 | 變更重點 |
| :--- | :--- | :--- |
| `[NEW]` | `src/clips_manifest.py` | Track M 直建引擎（快取載入、資格判定、打擊／投球／守備時間推算與共用解析函式） |
| `[MODIFY]` | `src/import_gemini_manifest.py` | 共用解析函式改由 `src/clips_manifest.py` 匯入，維持校準工具與測試向後相容 |
| `[MODIFY]` | `src/highlights_sync.py` | 新增 Google Drive API / Local 增量同步 `pa_clips_manifest.json` 至 `data/gemini_manifests/` |
| `[MODIFY]` | `src/clips_pipeline.py` | 新增 `--manifest-mode` / `--manifest-dir` 分流，命中場次完全跳過軌道 A/B/C，補齊單調性與入庫保護 |
| `[MODIFY]` | `src/clips_vlm_fallback.py` | `PROTECTED_ALIGN_METHODS` 新增 `"gemini_manifest"` |
| `[MODIFY]` | `src/clips_asr.py` | 保護錨點清單納入 `"gemini_manifest"` |
| `[MODIFY]` | `src/export_clips_json.py` | 統計並輸出 `manifest_clips` 計數 |
| `[MODIFY]` | `src/export_pbp_review.py` | Gameday 膠囊支援 `gemini_manifest` `✦` 星標顯示 |
| `[MODIFY]` | `web/src/types/data.ts` | `ClipAlignMethod` 新增 `"gemini_manifest" \| "gemini_manifest_interp"` |
| `[MODIFY]` | `web/src/views/player-clips.ts` | 補齊新對齊方式中文 Tooltip、高精度樣式與 `✦` 星標渲染 |
| `[MODIFY]` | `.github/workflows/sync-highlights.yml` | 納入 `data/gemini_manifests/` 異動偵測、提交與 `manifests_only` 觸發開關 |
| `[MODIFY]` | `scripts/modal_clips_scheduler.py` | CPU 守門辨識 Manifest 場次免抓影片／免開 GPU |
| `[MODIFY]` | `scripts/cloud_clips_update.py` | 透傳 `--manifest-mode` 並豁免 Manifest 場次本地影片檢查 |
| `[NEW]` | `tests/test_clips_manifest.py` | Track M 完整離線單元測試（單片／多段、打擊／投球含中繼／守備含非 PA、漏切內插、分流零三軌驗證） |
| `[MODIFY]` | `tests/test_highlights_sync.py` | 擴充 Drive API 與 Local 模式增量同步 `pa_clips_manifest.json` 測試（md5 去重、`--manifests-only`、`--dry-run`、無效 JSON 容錯） |
| `[NEW]` | `IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md` | 本實行計畫定稿文件 |

---

## 六、驗證與測試計畫（Verification Plan）

### 1. Automated Tests（自動化測試與強制驗證閘道）

1. **新增與既有 Python 離線單元測試（全部必過）**：
   ```powershell
   .venv\Scripts\pytest.exe tests/test_clips_manifest.py tests/test_highlights_sync.py tests/test_import_gemini_manifest.py tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_modal_clips_scheduler.py tests/test_cloud_clips_update.py
   ```
   - `tests/test_clips_manifest.py` 涵蓋重點：
     - 打擊（含 `batter_enter_sec` 與無 `batter_enter_sec` 減 5s 情境）；
     - 守備（PA 附帶守備減 5s、非 PA 事件命中 `non_pa_event_anchors`、未命中時夾擠內插）；
     - 投球（半局首位先發由第 1 對手 PA 反推、中繼換投由 `non_pa_event_anchors` 或前後 PA 夾擠）；
     - 單場多段影片（Part 1 / Part 2 兩份 Manifest 合併）；
     - 單半局漏切 1 個 PA 時降級 `gemini_manifest_interp` 不錯位；
     - 整合測試以 monkeypatch 斷言：命中 Track M 時 `ensure_scorebug_scans`、`refine_clips_with_asr`、`refine_clips_with_vlm_fallback` 呼叫次數皆為 `0`，混合批次僅未命中場次進入三軌；
     - `data/player_clip_overrides.csv` 純人工覆寫仍高於 `gemini_manifest`。
   - `tests/test_highlights_sync.py` 擴充重點：
     - Mock Drive API 掃描多層子資料夾下載 `pa_clips_manifest.json` 至 `data/gemini_manifests/{video_id}.json`；
     - 第二次執行因 `md5Checksum` 相同完全跳過下載（增量冪等）；
     - `--manifests-only` 無須 YouTube service 且不移動任何影片；
     - `--dry-run` 零下載零寫入；
     - 無法解析 `video_id` 或無效 JSON 時安全警告略過。
2. **後端資料庫與靜態 JSON 強制閘道（`AGENTS.md`）**：
   ```powershell
   .venv\Scripts\python.exe src/verify.py
   .venv\Scripts\python.exe src/export_json.py
   .venv\Scripts\python.exe src/export_clips_json.py
   ```
3. **前端 TypeScript / Vitest / Vite / MWG 強制閘道（`AGENTS.md`）**：
   ```powershell
   cd web; npm run typecheck; npm test; npm run build
   cd ..; npx modern-web-guidance@latest legacy-scan ./web/src
   ```

### 2. Manual Verification（人工實測驗收）

1. **Google Drive API 乾跑與增量同步實測**：
   - 執行 `.venv\Scripts\python.exe src/highlights_sync.py --manifests-only --dry-run`，確認列出雲端 `highlights/` 下各場子資料夾之 `pa_clips_manifest.json` 與對應 `video_id`。
   - 執行 `.venv\Scripts\python.exe src/highlights_sync.py --manifests-only`，確認成功快取至 `data/gemini_manifests/{video_id}.json` 與 `manifest_index.json`，且重複執行全數跳過未變更檔。
2. **單場免三軌實測驗證（以已有 Manifest 之場次如 `match_id=157`）**：
   - 執行 `.venv\Scripts\python.exe src/clips_pipeline.py --match-ids 157 --parse-only --manifest-mode only`，確認秒數級完成（完全跳過 OCR / ASR / VLM），且資料庫 `player_video_clips` 完整產出該場打擊、投球、守備片段。
   - 檢視 Gameday 網頁與前端第五頁籤，確認秒數跳轉正確，Tooltip 正確顯示「Gemini 逐打席精華時間軸精準鎖定」。

---

## 七、潛在風險與防呆清單

- **風險 1：舊版 Manifest 缺少 `official_batter` 且單半局打席數與官網不符**  
  → `check_game_manifest_eligibility()` 直接回傳 `False`，該場安全回退既有三軌，絕不造成整半局錯位。
- **風險 2：Google Drive 中同一 `video_id` 出現多份重複 `pa_clips_manifest.json`**  
  → 依 `modifiedTime` 取最新版本覆寫本地快取，並於日誌印出 `[WARN]` 提示。
- **風險 3：海盜內戰（白隊 vs 黑隊，同一 `video_id` 對應兩個 `match_id`）**  
  → 快取以 `video_id` 索引，兩個 `match_id` 會各自依據自身的 `pirate_side` 從同一份 `{video_id}.json` 獨立生成各自的打擊／投球／守備片段，互不干擾。
- **風險 4：已移入 `uploaded/` 的影片但 `pa_clips_manifest.json` 仍留在母資料夾**  
  → `list_drive_manifest_files()` 獨立於影片上傳狀態掃描母資料夾（忽略 `uploaded/` 與 `mp4_segments/`），確保已上傳完影片的場次一樣能自動抓回 Manifest。
