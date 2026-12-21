# 「Manifest 免三軌快速通道（Track M）」實行計畫 (IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md)

> **更新日期**：2026-12-21  
> **版本狀態**：審核定稿 v2.1（**方案 1A ＋ 方案 2B 雙向補強 ＋ 預設 `DEFAULT_MANIFEST_MODE = "only"`**，保留 `auto`/`off` 單鍵切回彈性＋全部 P0/P1/P2 風險防護補強）  
> **適用環境**：Python 3.11+（後端管線）＋ Google Drive API v3 ＋ Vanilla TypeScript / Vite（`web/` 前端）＋ GitHub Actions / Modal  
> **核心目標**：利用每場比賽 `highlights/` 子資料夾下的 `pa_clips_manifest.json`（涵蓋攻守雙方所有半局），由 `src/highlights_sync.py` 增量拉取並經白名單去敏快取至 `data/gemini_manifests/{video_id}.json`（納管 Git）；於 `src/clips_pipeline.py` 新增 **Track M（Manifest 快速通道）**，將全域預設設為 **`DEFAULT_MANIFEST_MODE = "only"`**，預設直接結合官網逐打席事件秒速建出全場「打擊／投球／守備」影片片段，**無 Manifest 場次安靜 `[SKIP]` 略過等待，絕不自動觸發 OCR / Whisper / VLM 三軌與 GPU**（既有 DB 歷史三軌片段與 `skipped_halves` 半局 100% 保留，確保單場臨時跑 `auto` 補齊之半局不被隔日 CI 清零）。同時透過 **GitHub Actions 免 GPU 雙入口（`sync-highlights.yml` ＋ `update-data.yml`）** 自動增量拉取雲端去敏 Manifest、完整重繪 Gameday 逐打席秒數膠囊與 `✦` 星標，並輸出 `[PENDING_MANIFEST]` 待補場次對帳摘要，一步到位全自動更新網站且 **100% 保留 `auto`/`off` 單鍵切回彈性**。

---

## 一、背景、已確認需求與現況基線（Baseline after `0b5da3d`）

### 1.1 現況基線盤點

| 模組／工作流 | Commit `0b5da3d` 現況 | 本計畫待實作／修正項目 |
| :--- | :--- | :--- |
| `src/highlights_sync.py` | **已上線**：`sync_gemini_manifests()`、`manifest_index.json`、`--manifests-only` 基礎增量同步 | **加固**：寫入前 `sanitize_manifest_payload()` 白名單去敏；多段影片資料夾無 `source` 時拒絕猜測 `src_vids[0]` |
| `.github/workflows/sync-highlights.yml` | **已上線**：納管 `data/gemini_manifests/` 並支援 `manifests_only` | **升級（方案 2B 入口 A＋P0-2/P0-3 補強）**：新增 `data/raw_html` 快取、`run_track_m_clips`（預設 `true`）執行 `clips_pipeline.py --manifest-mode only`，並改跑 `export_pbp_review.py --all` ＋ `--sync-highlights` 確保新場次建立與逐打席 `&t=Xs` 秒數膠囊／`✦` 星標完整重繪；新增選配 `sync_youtube_sources`（預設 `false`）支援完賽當晚同步原片配對；舊 `run_manifest_import` 預設改 `false` |
| `.github/workflows/update-data.yml` | 每日 `09:41` 僅執行 `run_pipeline.py` 同步賽果與原片配對 | **升級（方案 2B 入口 B＋P0-3 補強）**：安裝 `requirements-highlights.txt`，若具 Google Drive OAuth Secrets 先執行 `highlights_sync.py --manifests-only` 自動拉取雲端最新去敏 Manifest（失敗僅警告不阻斷賽果同步）；`run_pipeline.py` 後自動接續 `clips_pipeline.py --manifest-mode only`、Gameday `--all` 與 `player-clips.json` 匯出，並將 `data/gemini_manifests` 納入異動偵測與提交 |
| `src/clips_manifest.py` | 尚未建立 | **新建（純標準庫零重型依賴）**：定義 `DEFAULT_MANIFEST_MODE = "only"`、白名單去敏、跨片同半局拼合、晚開播豁免、配對率門檻、`allow_partial_halves`、回傳 `skipped_halves` 供入庫保護、開局/中繼投球判定（開局投手缺 `pa_enter_sec` 改標 `gemini_manifest_interp` / `medium`）、物理空窗內插、同名消歧 |
| `src/import_gemini_manifest.py` | 獨立存在，會寫入 `[gemini_manifest]` 自動列至 `overrides.csv` | **修正**：共用函式改由 `src/clips_manifest.py` 匯入；偵測 DB 場次已為 `gemini_manifest` / `gemini_manifest_interp` 時預設自動跳過 |
| `src/clips_pipeline.py` | 僅有三軌流程；頂層強綁定 `cv2`/`numpy`/`pypinyin`；`apply_manual_overrides()` 未區分純人工與自動列 | **整合與修正**：預設 `--manifest-mode only`、`--since` 改為 `default=None`（`only` 模式未顯式傳時不套用 `2026-10-01` 截斷）、輕量 CI 安全匯入（Guarded Imports）、`only` 模式候選 `match_ids` 預篩選＋未配對原片明確 `[WARN]`、略過 `[gemini_manifest]` 舊自動覆寫列、補齊 Stage 1/2/3 保護、`store_player_clips_to_db()` 禁止刪除 `skipped_halves` 既有片段並允許覆寫歷史自動校準殘留之舊 `manual_override`、結尾輸出 `[PENDING_MANIFEST]` 待補清單 |
| `src/clips_vlm_fallback.py` & `src/clips_asr.py` | 未保護 `gemini_manifest` | **修正**：將 `"gemini_manifest"` 納入保護錨點清單（切回 `auto` 時保護 Track M 結果不被覆寫） |
| `src/audit_match_clips.py` | 啟發式間隔規則未豁免 `gemini_manifest` | **修正**：避免真實短打席後換投、緊密換局或開局投球與首棒短打席守備 `< 10s` 觸發 `error` / `warning` 假紅燈與假黃燈（涵蓋 `RELIEVER_ENTRY_TOO_CLOSE`、`HALF_SWITCH_TOO_SHORT` 與 `DUPLICATE_OR_STACKED_TIMESTAMP`） |
| `src/export_clips_json.py` & `src/export_pbp_review.py` | 僅計數／加星 `dual_track` | **擴充**：新增 `manifest_clips` 計數與 `gemini_manifest` 膠囊 `✦` 星標 |
| `web/src/types/data.ts` & `web/src/views/player-clips.ts` | 未含 `gemini_manifest*` 型別；圖例與第 4 張 KPI 硬編碼「雙軌語音精修」 | **同步**：補齊型別、Tooltip、`.clip-pill--dual`、`✦` 星標、圖例與 KPI 標題/副標/計數 |
| `web/vite-plugin-local-clips.ts` | 本機開發面板呼叫 `clips_pipeline.py` 未帶 `--manifest-mode` | **修正（P2）**：顯式傳入 `--manifest-mode auto`（並支援選填模式 `"auto" \| "only" \| "off"`），確保本機面板所選 Whisper 模型與 ASR 選項不因全域預設 `only` 而靜默失效 |
| `scripts/modal_clips_scheduler.py` & `scripts/cloud_clips_update.py` | 缺 `video_timelines` / `transcripts` 必開 GPU；`cpu_image` 無爬蟲依賴 | **加固並保留切回彈性**：預設匯入 `DEFAULT_MANIFEST_MODE = "only"`；透過 `manifest_eligible_vids` 阻斷無限開 GPU 空轉、提供免 GPU 輕量 CPU 路徑、豁免 `yt-dlp` 預檢與 GPU 預熱 |

### 1.2 核心需求與架構不變量

1. **Manifest 涵蓋範圍已確認**：每場比賽之 `pa_clips_manifest.json` 皆包含「**攻守雙方所有半局**」（海盜進攻半局與海盜守備／對手進攻半局），因此可單憑 Manifest ＋ 官網 HTML 文字紀錄同時產出三類片段：
   - **打擊 (`batting`)**：海盜進攻半局之各打席開始秒數；
   - **守備 (`fielding`)**：海盜守備半局之打席附帶守備（刺殺／接殺／傳球，共用該對手打席之 `event_index`）與非打席守備（`non_pa_event_anchors`，如盜壘阻殺、牽制、本壘觸殺）；
   - **投球 (`pitching`)**：海盜守備半局之開局與中繼登板（stint）時間。
2. **既有架構與不變量保護**：
   - **100% 保留傳統三軌程式碼與單鍵切回彈性**：不刪除任何軌道 A / B / C 實作；預設 `DEFAULT_MANIFEST_MODE = "only"` 時無 Manifest 場次直接 `[SKIP]`，單場臨時跑三軌或未來全面切回 `auto`（可回退三軌）皆零重構成本。
   - 歷史舊比賽已存在 `pirates.db` 中的三軌片段 100% 保留不動。
   - 嚴禁改動 `src/clips_scorebug.py` 前置緩衝常數（`PRE_ROLL_PA_SEC = 5`、`PRE_ROLL_PITCH_SEC = 5`、`PRE_ROLL_FIELD_SEC = 12`）。
   - `data/player_clip_overrides.csv` 中的**純人工微調列**（`note` 不以 `[gemini_manifest]` 開頭）永遠保持最高優先級，絕不被 Track M 覆蓋。
   - 嚴格遵守 `player_uid` 歸戶，並從排行榜、球員名單與片段匯出排除 `coach_pitch_888`。

---

## 二、已定案之設計決策（Confirmed Design Decisions）

> [!NOTE]
> **決策 1（定案：方案 1A）：`data/gemini_manifests/` 納入 Git 版本控制 ＋ 寫入前白名單欄位去敏瘦身**
> - `data/gemini_manifests/{video_id}.json` 與 `manifest_index.json` 納入 Git 追蹤（維持 `0b5da3d` 現狀，不加入 `.gitignore`）。單場檔案去敏後僅約 10~30 KB，本機、GitHub Actions、Colab 與 Modal 皆可完全離線直接讀取。
> - **隱私去敏鐵律**：`highlights_sync.py` 寫入本地快取 `data/gemini_manifests/{video_id}.json` 前，**必須呼叫 `sanitize_manifest_payload()` 進行白名單欄位過濾**：
>   - **頂層允許欄位**：`schema_version`、`source`、`video_id`、`unrecorded_halves`（選填）、`clips`、`non_pa_event_anchors`；
>   - **`clips[]` 允許欄位**：`pa_id`、`pa_index`、`inning_half_guess`、`official_batter`（僅官網遮罩姓名）、`batter_enter_sec`、`clip_start_sec`、`clip_end_sec`、`result_short`；
>   - **`non_pa_event_anchors` 允許欄位**：`text`（對齊官網遮罩文字）、`start_sec`、`end_sec`、`event_type`；
>   - 自動剝除任何可能夾帶主播口播**未遮罩真實全名**之聽寫或自由備註欄位（例如 `asr_text`、`raw_transcript`、`batter_raw`、`notes`、`commentary` 等）。
> - **增量去重相容性**：`manifest_index.json` 仍記錄**雲端原檔**之 `md5_checksum`、`modified_time`、`size_bytes`，確保本地檔案經去敏瘦身後，不影響下次執行零下載增量跳過判斷。

> [!NOTE]
> **決策 2（定案：方案 2B 雙向補強 ＋ 預設 `DEFAULT_MANIFEST_MODE = "only"`，保留 `auto`/`off` 單鍵切回彈性）**
> - **單一真相常數**：於 `src/clips_manifest.py` 定義 `DEFAULT_MANIFEST_MODE = "only"` 與 `ALLOWED_MANIFEST_MODES = ("only", "auto", "off")`，由 `src/clips_pipeline.py` 與 `scripts/cloud_clips_update.py` 統一匯入作為預設值（本機開發外掛 `web/vite-plugin-local-clips.ts` 則顯式傳入 `--manifest-mode auto` 以維持本機三軌體驗）。
> - **GitHub Actions 免 GPU 雙入口全自動上線（方案 2B ＋ P0-2 / P0-3 補強）**：
>   1. **入口 A（`.github/workflows/sync-highlights.yml` — 官網文字已出、後放 Manifest）**：同步去敏 Manifest 與執行 `highlights_match.py` 後（若完賽當晚 `update-data.yml` 尚未執行，可勾選選配 `sync_youtube_sources=true` 先跑 `youtube_sync.py` + `youtube_match.py` 補齊原片配對），直接執行 `clips_pipeline.py --manifest-mode only` → `export_pbp_review.py --all` → `export_pbp_review.py --sync-highlights` → `export_clips_json.py` → `verify.py` → `export_json.py`，確保新場次建立 Gameday HTML 且所有場次完整重繪逐打席 `&t=Xs` 秒數膠囊與 `✦` 星標後當場提交並部署 GitHub Pages（同時將舊版寫入 `overrides.csv` 的 `run_manifest_import` 預設值改為 `false`，杜絕雙軌覆蓋汙染）。
>   2. **入口 B（`.github/workflows/update-data.yml` — 先放 Manifest、隔天 `09:41` 官網文字才出，或僅上傳雲端忘記手動按入口 A）**：安裝 `requirements-crawler.txt` ＋ `requirements-highlights.txt`；若具備 Google Drive OAuth Secrets，先執行條件式 `highlights_sync.py --manifests-only` 自動增量拉取雲端最新去敏 Manifest（若缺 Secrets 或網路暫時異常僅印 `::warning::` 退回讀取 Git 內既有快取，絕不阻斷賽果同步）。接續於 `run_pipeline.py` 後自動執行 `clips_pipeline.py --manifest-mode only` → `export_pbp_review.py --all` → `export_clips_json.py` → `export_json.py` → `verify.py`，並將 `data/gemini_manifests`、`web/public/data/player-clips.json`、`web/public/gameday`、`data/review_pages` 納入異動偵測與提交，觸發自動部署。
> - **可逆性與單鍵切回契約（Reversibility Contract）**：
>   - **單場臨時跑三軌（免改程式）**：執行 `python src/clips_pipeline.py --match-ids <ID> --manifest-mode auto`，該場即自動回退傳統三軌補齊；後續每日 CI 執行 `--manifest-mode only` 時，因 `store_player_clips_to_db()` 嚴格保護 `skipped_halves` 不列入 `stale_ids` 刪除，已用三軌補齊的漏錄半局片段絕不會被隔日 CI 清零。
>   - **全面切回「優先 Track M、無檔自動回退三軌」**：僅需將 `src/clips_manifest.py` 中 1 行 `DEFAULT_MANIFEST_MODE` 改回 `"auto"` 並恢復 Modal 排程即可（GitHub Actions 固定帶 `--manifest-mode only` 可繼續免費秒速處理有 Manifest 場次，本機／Modal 自動接手無 Manifest 場次三軌備援，資料庫雙向無損）。

---

## 三、整體系統架構與資料流

```mermaid
flowchart TD
    GD["Google Drive highlights/ 資料夾\n(各場精華 .mp4 ＋ pa_clips_manifest.json)"]
    YT["YouTube 頻道\n(精華影片 unlisted 上傳)"]
    HS["src/highlights_sync.py\n(Drive API / Local 雙用增量同步\n＋ sanitize_manifest_payload 白名單去敏)"]
    MC["data/gemini_manifests/\n{video_id}.json (已去敏・納管 Git)\n＋ manifest_index.json (存原檔 MD5)"]
    GHA_HL["GitHub Actions 入口 A\nsync-highlights.yml (--manifest-mode only\n＋ 選配 sync_youtube_sources)"]
    GHA_DATA["GitHub Actions 入口 B\nupdate-data.yml 每日 09:41\n(先跑 --manifests-only 再跑 --manifest-mode only)"]
    ME["src/match_events.py\n官網單場 HTML 解析 (player_uid / match_events)\n(共用 data/raw_html 快取)"]
    ROUTER{"src/clips_pipeline.py\nDEFAULT_MANIFEST_MODE = 'only'\n(支援 --manifest-mode only / auto / off\n＋ 結尾輸出 PENDING_MANIFEST)"}
    SKIP["安靜 [SKIP] 略過等待\n(保留 DB 既有歷史片段，不開 GPU)"]
    TM["Track M: src/clips_manifest.py\n純標準庫直建 batting / pitching / fielding / pre_broadcast\n(回傳 clips + skipped_halves，跳過 OCR / ASR / VLM)"]
    TABC["傳統三軌備援 (保留封存)\n僅在明確切回 auto / off 時啟動\n軌道 A Scorebug -> 軌道 B ASR -> 軌道 C VLM"]
    POST["共用後處理閘道\nStage 1/2/3 單調性淨化 (保護 gemini_manifest)\n-> 僅套用純人工覆寫 -> SQLite\n(保護 skipped_halves 不誤刪，舊自動列無縫升級)"]
    AUD["src/audit_match_clips.py\n(對 gemini_manifest 豁免間隔假紅燈／假黃燈)"]
    EXP["src/export_clips_json.py & src/export_pbp_review.py\n入口 A/B 皆完整重繪 Gameday 逐打席膠囊與 ✦ 星標\n＋ player-clips.json (含 manifest_clips)"]
    WEB["web/ 前端第五頁籤 ＋ GitHub Pages\n顯示高精度 ✦ 星標・更新圖例與 KPI 文案"]

    GD -->|精華 .mp4 上傳| YT
    GD -->|增量下載 JSON＋白名單去敏| HS
    GHA_DATA -.->|有 Secrets 時先觸發 --manifests-only| HS
    HS --> MC
    MC --> GHA_HL
    MC --> GHA_DATA
    GHA_HL --> ROUTER
    GHA_DATA --> ROUTER
    ME --> ROUTER
    ROUTER -->|通過資格| TM
    ROUTER -->|無 Manifest / only 模式| SKIP
    ROUTER -.->|切回 auto / off 時| TABC
    TM --> POST
    TABC -.-> POST
    POST --> AUD
    POST --> EXP
    EXP --> WEB
```

---

## 四、分元件詳細技術設計（Proposed Changes）

### 元件 1：純標準庫 Manifest 解析、去敏與 Track M 直建引擎（核心模組）

#### [NEW] `src/clips_manifest.py`

建立**純 Python 標準庫**（不匯入含 `cv2`/`numpy` 之 `src/clips_scorebug.py`，確保 GitHub Actions 輕量環境零額外依賴即可執行）的 Track M 核心模組：

1. **模式與快取常數、白名單去敏與讀取**：
   - `DEFAULT_MANIFEST_MODE = "only"`（單一真相預設常數，未來切回可回退三軌僅需改此 1 行為 `"auto"`）
   - `ALLOWED_MANIFEST_MODES: tuple[str, ...] = ("only", "auto", "off")`
   - `DEFAULT_MANIFEST_CACHE_DIR = Path("data/gemini_manifests")`
   - `DEFAULT_MANIFEST_INDEX_PATH = DEFAULT_MANIFEST_CACHE_DIR / "manifest_index.json"`
   - `MANIFEST_PA_PRE_ROLL_SEC = 5`、`MANIFEST_FIELD_PRE_ROLL_SEC = 5`（守備對齊決勝球前 5 秒，**不修改** `clips_scorebug.py` 之 `PRE_ROLL_FIELD_SEC = 12`）
   - `MANIFEST_PITCH_PRE_ROLL_SEC = 5`、`MANIFEST_PITCH_FALLBACK_PRE_ROLL_SEC = 10`
   - `PRE_BROADCAST_FIRST_START_MAX_SEC = 120`（晚開播前序半局豁免判斷門檻）
   - `MIN_HALF_PA_MATCH_RATIO = 0.5`、`MAX_HALF_UNMATCHED_PAS = 2`、`MIN_GAME_PA_MATCH_RATIO = 0.75`
   - `sanitize_manifest_payload(payload: dict[str, Any], resolved_video_id: Optional[str] = None) -> dict[str, Any]`：執行決策 1A 白名單欄位過濾，嚴格剔除任何非白名單欄位（防止主播未遮罩口播真名進入 Git）。
   - `load_manifest_cache_by_video_id(manifest_dir: Path = DEFAULT_MANIFEST_CACHE_DIR) -> dict[str, tuple[Path, dict[str, Any]]]`：掃描 `manifest_dir/*.json`（略過 `manifest_index.json`、`.tmp*` 與隱藏檔），優先以 `extract_youtube_video_id(payload.get("source", ""))`（缺失時回退檔名 stem 之 11 碼 ID）建立 `video_id -> (path, payload)` 映射。

2. **抽離共用純函式與同名球員時序消歧**（修正項 9）：
   - 抽離 `extract_youtube_video_id(source: str) -> Optional[str]`
   - 抽離 `normalize_half_label(label: str) -> Optional[tuple[int, str]]`
   - 抽離 `match_non_pa_event(anchor_text, half_events, used_event_indices) -> Optional[dict[str, Any]]`
   - `align_pa_sequence_with_batters(m_clips, db_pas) -> list[tuple[int, int]]`：
     - 保留順序 LCS DP；
     - **同名球員漏切時序消歧**：當同半局存在同遮罩姓名打者（如兩位 `蔡〇宇`）且發生漏切導致 DP 出現等分多解時，比對各候選配對相對前後已鎖定錨點之 `clip_start_sec` 時序比例位置，優先選擇與相鄰打席節奏最一致的配對，避免固定偏向較早棒次。

3. **跨片同半局無縫拼合**（修正項 5）：
   - 針對單場多段影片（Part 1 / Part 2），不再採取「重複半局二選一」策略（避免直播斷在半局中間時丟失前半局錨點或指錯 `video_id`）。
   - 改依 `game["youtube_videos"]` 的 `sort_order` 順序，將同一 `(inning, half_side)` 跨影片的 `(video_id, clip)` 串接為單一複合序列（`compound_clips`），再與官網 `hi["events"]` 的 `is_plate_appearance` 清單（涵蓋海盜進攻與對手進攻半局）執行一次序列 DP 對齊。
   - 若 Part 1 尾端與 Part 2 開頭重疊收錄同一個打席（同 `official_batter` 且時序重疊），DP 僅配對一次；重疊候選中優先保留具備 `batter_enter_sec` 者（次之保留較早 `sort_order` 影片）並記錄 `[WARN]`。
   - `non_pa_event_anchors` 亦攜帶來源 `video_id` 合併成同一半局清單，各自綁定正確原片 `video_id`。

4. **依模式自動切換之場次資格檢查 `check_game_manifest_eligibility(game, manifests_by_vid, *, allow_partial_halves: bool = False)`**（修正項 6 ＋ `only` 模式漏錄半局強化）：
   - 呼叫端傳入 `allow_partial_halves=(manifest_mode == "only")`，回傳 `(eligible: bool, reason: str, details: dict[str, Any])`。
   - **通過條件**：
     1. 至少有 1 支關聯影片命中 `manifests_by_vid` 且至少 1 個具實質事件半局命中；
     2. **晚開播（`pre_broadcast`）前序半局豁免**：若開局前序連續 1~N 個具事件半局於首支命中 Manifest 完全無資料，且「首支影片首個命中半局的最小時間點 `<= 120s`」或「Manifest 的 `unrecorded_halves` 明確列有該半局」，則將這些前序半局標記為 `pre_broadcast_halves`（產出 `start_sec = 0`、`pre_broadcast`）；
     3. **中間／尾段缺漏半局策略（依 `allow_partial_halves` 自動分流，統一產出 `details["skipped_halves"]`）**：
        - `details["skipped_halves"]: set[tuple[int, str]]` 明確記錄所有未涵蓋之 `(inning, half_side)`（包含直播中途斷線漏錄半局，以及多段影片 Part 1 / Part 2 中尚未產出 Manifest 分段所屬之半局）；
        - **`allow_partial_halves=True`（預設 `only` 模式，不回退三軌）**：上述漏錄或未收錄分段之半局**印出 `[WARN]` 標記於 `details["skipped_halves"]` 略過該半局片段**，不因單半局漏錄就讓整場其餘已收錄半局無法產出，並將 `skipped_halves` 傳遞至 `store_player_clips_to_db()` 嚴格保護既有 DB 片段不被誤刪；
        - **`allow_partial_halves=False`（切回 `auto` 模式，可回退三軌）**：中間或尾段半局缺漏一律回傳 `(False, reason, {})`，無縫將整場交由傳統三軌補齊。
     4. **舊版無 `official_batter` 半局**：每個已收錄且含 PA 的半局，Manifest 打席數必須與官網 `db_pas` 數量**完全相等**；
     5. **新版含 `official_batter` 半局品質門檻**：每個已收錄且含 PA 的半局，**配對率須 `>= 50%`（或未配對 PA 數 `<= 2` 筆）**，且**全場所有已收錄半局之總 PA 配對率須 `>= 75%`**，防止 `1/8` 低配對率整局盲推退化。

5. **單場三類片段直建 `align_game_from_manifests(game, manifests_by_vid, *, allow_partial_halves: bool = False) -> tuple[list[dict[str, Any]], set[tuple[int, str]]]`**：
   - 統一回傳 `(clips, skipped_halves)`，供 `src/clips_pipeline.py` 同時寫入 `clips_by_match[mid]` 與 `preserved_halves_by_match[mid]`。
   - **Step A — 建構逐半局與逐事件時間表（`ev_time_map` & `half_time_map`）**：
     - **開播前半局（`pre_broadcast_halves`）**：為該半局所有事件填入 `start_sec = 0`、`video_id = first_manifest_video_id`、`method = "pre_broadcast"`、`confidence = "low"`。
     - **中途漏錄／缺分段半局（`skipped_halves`，僅 `only` 模式）**：略過不建立 `ev_time_map`，不產出錯誤秒數片段，並原樣回傳供入庫保護既有 DB 紀錄（多段影片缺檔分段、單場跑 `auto` 補齊之三軌半局、以及該半局純人工覆寫皆不被刪除）。
     - **已配對 PA**：
       - `clip_start_sec = float(mc["clip_start_sec"])`、`clip_end_sec = float(mc.get("clip_end_sec") or clip_start_sec)`；
       - `pa_enter_sec = float(mc["batter_enter_sec"])`（若無為 `None`）；
       - `pa_span_start = max(0, int(round(pa_enter_sec)))`（若無 `pa_enter_sec` 則 `max(0, int(round(clip_start_sec)) - MANIFEST_PA_PRE_ROLL_SEC)`）；
       - `pa_span_end = max(pa_span_start, int(round(max(clip_start_sec, clip_end_sec))))`；
       - `batting_start_sec = pa_span_start`；
       - `fielding_start_sec = max(0, int(round(clip_start_sec)) - MANIFEST_FIELD_PRE_ROLL_SEC)`；
       - 標記 `video_id = mc_vid`、`align_method = "gemini_manifest"`、`confidence = "high"`。
     - **漏切 PA 與未命中非 PA 守備事件物理空窗內插**（修正項 8）：
       - 針對兩已配對錨點 `left_pa` 與 `right_pa` 之間的未配對 PA 或未命中 `non_pa_event_anchors` 之事件（如盜壘阻殺、牽制）：
         - 若同一 `video_id`，優先夾擠於物理空窗 **`[left_pa.pa_span_end, right_pa.pa_span_start]`**；
         - 若空窗為負或不足（`< 2s`），退而夾擠於 `[int(round(left_pa.clip_start_sec)) + 5, int(round(right_pa.clip_start_sec)) - 5]`；
         - 標記 `align_method = "gemini_manifest_interp"`、`confidence = "medium"`。
       - 位於該半局首／末錨點外側時，以固定步距 `25s` 外推，並**強制以同一 `video_id` 之相鄰半局邊界夾住**（下界 `>= prev_half_end_sec + 10`；上界 `<= next_half_start_sec - 10` 或影片 `duration_sec - 5`），杜絕跨半局時間倒置。
     - **已命中 `non_pa_event_anchors` 之非 PA 事件**：
       - 寫入 `fielding_start_sec = max(0, int(round(anchor_start)) - MANIFEST_FIELD_PRE_ROLL_SEC)`（與 `pa_span_start/end`），標記 `gemini_manifest` / `high`。
     - 計算並填入各半局 `half_start_sec` 與 `half_end_sec`，供後續單調性淨化與邊界檢核使用。

   - **Step B — 組裝全場所有海盜球員片段（嚴格對齊 `player_video_clips` 欄位）**：
     - **1. 打擊 (`batting`)**：查 `ev_time_map[(hlabel, event_index)]`，寫入 `batting_start_sec`，並保留 `runner_notes` 串接至 `event_detail`。
     - **2. 投球 (`pitching`) — 精準區分半局開局／跨局續投／中繼換投**（修正項 3）：
       - 遍歷 `p_data["pitching_stints"]`，對該守備半局之官網 `half_pa_events` 計算：
         - `prev_pas = [e for e in half_pa_events if e["event_index"] < st_idx]`（僅考慮具時間表之對手 PA）
         - `next_pas = [e for e in half_pa_events if e["event_index"] >= st_idx]`（**必須使用 `>=`**，因跨局續投未寫 `換投` 列時，`start_event_index` 等於首名對手打者之 `event_index`）
       - 時間判定優先序：
         1. 若該半局位於 `skipped_halves`：略過；若為 `pre_broadcast`：`start_sec = 0`、`align_method = "pre_broadcast"`、`confidence = "low"`；
         2. 若 `st_idx` 直接命中 `non_pa_event_anchors` 之換投錨點：`start_sec = max(0, int(round(anchor_start)) - MANIFEST_PITCH_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）；
         3. 若 `len(prev_pas) == 0`（**半局開局投手**；即使 `event_index=1` 為守備異動／代打導致 `st_idx >= 2` 亦正確命中）：
            - 取 `first_pa = next_pas[0]`（若存在）：
              - 具 `pa_enter_sec`：`max(0, int(round(first_pa.pa_enter_sec)) - MANIFEST_PITCH_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）；
              - 無 `pa_enter_sec`：`max(0, int(round(first_pa.clip_start_sec)) - MANIFEST_PITCH_FALLBACK_PRE_ROLL_SEC)`（**`gemini_manifest_interp` / `medium`**；因 `clip_start_sec` 通常對齊決勝球，若首棒纏鬥多球不可誤標 `high` / `✦`）；
            - 若整半局無任何對手 PA（罕見）：退回 `half_start_sec`（`gemini_manifest_interp` / `medium`）。
         4. 若 `len(prev_pas) > 0`（**半局中繼換投**）：
            - 取 `prev_pa = prev_pas[-1]` 與 `next_pa = next_pas[0]`（若存在）；
            - 若 `next_pa` 具 `pa_enter_sec`：`max(prev_pa.pa_span_end, int(round(next_pa.pa_enter_sec)) - MANIFEST_PITCH_PRE_ROLL_SEC)`（`gemini_manifest` / `high`）；
            - 若 `next_pa` 存在但無 `pa_enter_sec`：夾擠於 `[prev_pa.pa_span_end + 5, int(round(next_pa.clip_start_sec)) - 5]`（`gemini_manifest_interp` / `medium`）；
            - 若僅有 `prev_pa`（如換投後立即結束半局）：`min(half_end_sec, prev_pa.pa_span_end + 15)`（`gemini_manifest_interp` / `medium`）。
       - **`role_txt` 標籤判定**：嚴格比照 `clips_scorebug.py`，僅在 **`idx_p == 1 and len(prev_pas) == 0`**（該球員本場首個投球半局且為開局投手）時標記 `"先發"`，續投與中繼半局一律標記 `"登板"`；`label_short` 為 `f"{role_txt}・對{batters_faced_in_half}打席"`。
     - **3. 守備 (`fielding`)**：遍歷 `p_data["fielding_plays"]`，查 `ev_time_map[(hlabel, event_index)]`，寫入 `fielding_start_sec` 與 `label_short = f"[{fp['position']}] {fp['role']}"`。

   - **Step C — 排除 `coach_pitch_888`**（雙重保險，與 `match_events.py` 一致）。

#### [MODIFY] `src/import_gemini_manifest.py`

1. 將 `extract_youtube_video_id`、`normalize_half_label`、`_align_pa_sequence_with_batters`、`_match_non_pa_event` 改為從 `src/clips_manifest.py` 匯入並保留原函式名稱別名，確保 `tests/test_import_gemini_manifest.py` 與既有 CLI 工具 100% 向後相容。
2. **防逆向覆寫保護**（修正項 1）：`evaluate_manifest_file()` 若偵測到該場資料庫 `player_video_clips` 中已有 `align_method IN ('gemini_manifest', 'gemini_manifest_interp')` 的片段（原生 Track M 產出），預設自動略過並記錄 `[SKIP_NATIVE_TRACK_M]` 訊息，禁止將原生 Track M 片段再寫入 `player_clip_overrides.csv` 洗成 `manual_override`。

---

### 元件 2：Google Drive API 增量同步加固（基於 `0b5da3d`）

#### [MODIFY] `src/highlights_sync.py`

基礎 Drive API v3 / Local 增量同步、`manifest_index.json`（含 `md5Checksum`）、`--manifests-only` 與 `--no-manifests` 已於 `0b5da3d` 上線。本次針對審核風險進行兩項加固：

1. **寫入快取前執行白名單欄位去敏**（決策 1A）：
   - 於 `sync_gemini_manifests()` 解析 JSON 與驗證 `clips` 清單通過後、寫入 `data/gemini_manifests/{video_id}.json` 前，呼叫 `sanitize_manifest_payload(payload, resolved_video_id=video_id)` 並將去敏後 JSON 原子寫入；
   - `manifest_index.json` 仍記錄**雲端原檔**之 `md5_checksum`、`modified_time`、`size_bytes`，確保後續增量同步維持零下載跳過判斷。
2. **多段影片資料夾無 `source` 防張冠李戴**（修正項 10）：
   - 修改 `_resolve_manifest_video_id(payload, parent_folder_name)`：當 `payload.get("source")` 缺失而回退解析上層資料夾名稱時，**僅在 `len(src_vids) == 1` 時回傳 `src_vids[0]`**；若 `len(src_vids) > 1`（該資料夾對應多段原片），必須印出 `[WARN]` 並回傳 `None` 安全略過，避免誤寫入錯誤的 `{video_id}.json`。

---

### 元件 3：主影片管線、輕量 CI 安全匯入、單調性淨化與審核引擎整合

#### [MODIFY] `src/clips_pipeline.py`

1. **預設模式、`--since` 動態回退與 CLI 選項**：
   - `run_clips_pipeline()` 與 CLI `--manifest-mode` 預設值統一匯入 `DEFAULT_MANIFEST_MODE`（`"only"`），選項為 `ALLOWED_MANIFEST_MODES`（`"only" | "auto" | "off"`）；另新增 `--manifest-dir`（預設 `DEFAULT_MANIFEST_CACHE_DIR`）。
   - **CLI `--since` 改為 `default=None`**（解決 P1-2 歷史補檔被 `2026-10-01` 截斷，如 `2026-07-05` 之 `match_id=97`）：
     - 若 `since_date is None` 且 `manifest_mode == "only"` 且未指定 `match_ids`：**不套用 `"2026-10-01"` 日期下限**，直接以 `manifests_by_vid` 白名單反查 `match_videos` 涵蓋所有歷史與當季場次（為維持 CI 極速，可僅解析尚未全數為 `gemini_manifest*` 或本次快取異動之命中場次）；
     - 若 `since_date is None` 且 `manifest_mode in ("auto", "off")`：沿用既有預設 `"2026-10-01"`。
2. **輕量 CI 環境無重型依賴安全匯入（Guarded Track A/B/C Imports — 方案 2B 關鍵保障）**：
   - GitHub Actions 僅安裝 `requirements-crawler.txt` ＋ `requirements-highlights.txt`（不含 `cv2`、`numpy`、`pypinyin`、`faster-whisper`、`onnxruntime`）。
   - 將 `clips_pipeline.py` 頂層對 `src.clips_scorebug`、`src.clips_asr`、`src.clips_vlm_fallback` 的匯入改為 `try ... except ImportError` 安全匯入：
     - 在本機／Modal 完整環境維持原頂層函式屬性（100% 相容既有 pytest `monkeypatch.setattr`）；
     - 在輕量 CI 環境提供所需常數預設值（如 `PRE_ROLL_FIELD_SEC = 12`、`PRE_ROLL_PITCH_SEC = 5`、`PROTECTED_ALIGN_METHODS`）與延遲拋錯代理函式，使 `--manifest-mode only` 無須安裝數百 MB 視覺／語音套件即可秒速啟動執行。
3. **`manifest_mode == "only"` 候選 `match_ids` 預篩選與孤兒 Manifest 告警（P0-3 / P1-2）**：
   - 當 `manifest_mode == "only"` 且呼叫端未顯式指定 `match_ids` 時，先載入 `manifests_by_vid`：
     - 若 `manifests_by_vid` 為空 → 立即進入 `[PENDING_MANIFEST]` 對帳摘要並結束（0 次單場 HTML 網路請求）；
     - 若非空 → 由 SQLite `match_videos` 反查關聯這些 `video_id`（若顯式傳入 `since_date` 或 `video_id_filter` 則一併套用）的候選 `match_ids` 再傳入 `fetch_and_parse_matches()`，避免在 GitHub Actions 對數十場無 Manifest 的場次抓取單場 HTML。
     - **未配對原片明確告警**：若 `manifests_by_vid` 中有 `video_id` 在 `match_videos` 查無任何關聯場次，必須印出 `[WARN] Manifest video_id={vid} 尚未配對至任何 match_videos（可能原片尚未同步、標題未匹配或為 unlisted）`，避免無聲漏場。
4. **Step 1.5：Track M 分流邏輯**：
   - 呼叫 `check_game_manifest_eligibility(g, manifests_by_vid, allow_partial_halves=(manifest_mode == "only"))` 將 `games` 分為 `manifest_games` 與 `fallback_games`（被退件場次記錄至 `rejected_manifest_games` 供結尾摘要印出）；
   - `manifest_games` 直接呼叫 `clist, skipped_halves = align_game_from_manifests(g, manifests_by_vid, allow_partial_halves=(manifest_mode == "only"))` 填入 `clips_by_match[mid]`，記錄 `manifest_match_ids: set[int]` 與 `preserved_halves_by_match[mid] = skipped_halves`；
   - `manifest_mode == "only"` 時，未命中資格的場次僅印 `[SKIP]` 安全略過（**絕不動 DB 既有歷史片段**）；
   - **僅當 `fallback_games` 非空（`auto` 或 `off` 模式）時**，才執行軌道 A / B / C；當 `len(fallback_games) == 0` 時，直接跳過 OCR、Whisper 模型載入、影音下載與 VLM API 呼叫，秒數級完成。
5. **`apply_manual_overrides()` 區分純人工與 `[gemini_manifest]` 自動校準列**（修正項 1）：
   - 新增選填參數 `skip_gemini_auto_match_ids: Optional[set[int]] = None`（傳入 `manifest_match_ids`）；
   - 讀取 `data/player_clip_overrides.csv` 時，若 `match_id in skip_gemini_auto_match_ids` 且 `str(row.get("note") or "").strip().startswith("[gemini_manifest]")`，**自動略過該列**；
   - **純人工微調列**（`note` 不以 `[gemini_manifest]` 開頭）無論場次是否走 Track M 皆照常套用為最高優先級（`manual_override` / `high`），解決既有場次（如 `match_id=83, 84, 97, 154, 157`）被歷史自動列蓋回舊秒數與洗掉 `gemini_manifest` 標籤之衝突。
6. **`propagate_manual_anchors()` 強錨點擴充**（修正項 2）：
   - 合法強錨點條件由 `("dual_track", "scorebug_anchor")` 擴充為 `("gemini_manifest", "dual_track", "scorebug_anchor")`；
   - 夾擠內插時，若左右相鄰錨點之一為 `"gemini_manifest"` 且未標記 `"dual_track_bracket"`，內插結果標記為 `"gemini_manifest_interp"` / `"medium"`，避免被覆寫成 `"asr_half_interp"` 或 `"dual_track_bracket"`。
7. **`_sanitize_match_clips_monotonicity()` 全階段保護**（修正項 2）：
   - **Stage 1（打席加權 LIS）**：將 `"gemini_manifest"` 納入半局邊界越界檢查、`anchor_idxs`（權重 **`150`**，高於 `"dual_track"`，低於人工 `10000`）、`valid_anchors` 與 `good_pos`；重插時若鄰近錨點含 `"gemini_manifest"` 則標為 `"gemini_manifest_interp"` / `"medium"`。
   - **Stage 2（守備＋投球聯合單調性）**：`_DEFENSE_METHOD_WEIGHTS` 新增 `"gemini_manifest": 150` 與 `"gemini_manifest_interp": 35`。
   - **Stage 3a / 3b（相鄰防堆疊微調）**：跳過 `align_method == "gemini_manifest"`，避免改寫 Manifest 精準起點。
8. **`store_player_clips_to_db()` 雙重防誤刪、歷史殘留升級與防退化（P0-1 / P2-1）**：
   - 新增選填參數 `preserved_halves_by_match: Optional[dict[int, set[tuple[int, str]]]] = None` 與 `manifest_match_ids: Optional[set[int]] = None`。
   - **防誤刪 `skipped_halves` 既有片段（P0-1）**：計算 `stale_ids` 時，若既有 DB 紀錄之 `(int(r[3]), str(r[4]))` 位於 `preserved_halves_by_match.get(mid, set())`（即 Track M 本次略過之 `skipped_halves`），**嚴禁將其列入 `stale_ids` 刪除**，完整保留既有三軌片段、雙段影片尚未出 Manifest 之另一段半局、單場臨時跑 `--manifest-mode auto` 補齊之三軌半局與該半局既有純人工覆寫。
   - **歷史 `[gemini_manifest]` 殘留 `manual_override` 無縫升級（P2-1）**：因真正的純人工覆寫在入庫前已由 `apply_manual_overrides()` 標記為 `c["align_method"] == "manual_override"`，故當 `mid in (manifest_match_ids or set())` 且新結果 `c["align_method"] not in ("manual", "manual_override")` 時，即使既有 DB `old[2] in ("manual", "manual_override")`（例如現存 11 場 104 筆由舊 `import_gemini_manifest.py` 寫入之自動列），**一律不保留 `old`，直接以本次 Track M 產出之 `gemini_manifest` 或 `gemini_manifest_interp` 覆寫升級**。
   - 既有 DB 為 `"gemini_manifest"` 且新結果為傳統三軌（非人工）且 `preserve_higher_confidence=True` 時，禁止被三軌覆寫降級。
9. **結尾 `[PENDING_MANIFEST]` 待補場次對帳摘要（P1-1 可觀測性）**：
   - 於 `run_clips_pipeline()` 結束前查詢 SQLite，統計所有「已配對 `match_videos` 且已有 `match_events`（或非空比分），但 `player_video_clips` 為 0 筆」之場次，併同本次被 `check_game_manifest_eligibility()` 退件之 `rejected_manifest_games`，單行清楚輸出 `[PENDING_MANIFEST]` 清單（含 `match_id`、`match_date_iso`、對戰隊伍與 `video_id`），杜絕上游漏剪或配對率不足時靜默零片段。

#### [MODIFY] `src/clips_vlm_fallback.py` & `src/clips_asr.py`

- `src/clips_vlm_fallback.py`：`PROTECTED_ALIGN_METHODS` 新增 `"gemini_manifest"`，確保未來切回 `auto` 時 VLM 永遠不得覆寫 Track M 錨點。
- `src/clips_asr.py`：在保護錨點跳過判斷中納入 `"gemini_manifest"`。

#### [MODIFY] `src/audit_match_clips.py`（修正項 7 擴充 — P2-2）

- 在啟發式間隔檢查規則中辨識 `"gemini_manifest"`：
  - `RELIEVER_ENTRY_TOO_CLOSE`：若換投事件本身由 `"gemini_manifest"` 錨定（或與前一事件皆為 `"gemini_manifest"` / 人工錨點），略過或降為 `info` 層級，避免真實短打席後換投觸發 `error` 假紅燈；
  - `HALF_SWITCH_TOO_SHORT`：若跨半局前後事件皆為 `"gemini_manifest"` 直接鎖定，降為 `info` 提示而不報 `error`；
  - `DUPLICATE_OR_STACKED_TIMESTAMP`：當同半局前一節點含開局 `pitching`、後一節點為首棒 `fielding`（或兩相鄰節點皆含 `"gemini_manifest"` 且 `0 <= delta < 10`）時，略過或降為 `info`，避免首棒前兩球出局觸發假 `warning`。

#### [MODIFY] `src/export_clips_json.py` & `src/export_pbp_review.py`

- `src/export_clips_json.py`：於 `meta.counts` 新增 `manifest_clips`（計算 `align_method == "gemini_manifest"` 筆數），並於匯出摘要日誌一併印出。
- `src/export_pbp_review.py`：Gameday 膠囊星標條件更新為 `star = " ✦" if method in ("dual_track", "gemini_manifest") else ""`。

---

### 元件 4：前後端資料契約、圖例／KPI 文案同步與本機開發面板（`web/` — 修正項 7 ＋ P2）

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
3. **同步更新圖例 `legendEl` 與第 4 張 KPI 卡片文案／計數**：
   - `legendEl` 更新為：`"說明：✦ 表示高精度定位（本機語音雙軌精修或 Gemini 逐打席精華時間軸鎖定）；虛線框表示記分板缺漏或開播前區間推估。點擊任一膠囊將直接跳轉至對應 YouTube 開始秒數。"`
   - `kpiFielding` 標題更新為 `"守備與高精度定位"`；
   - `highPrecisionCount` 統計條件更新為 `c.align_method === "dual_track" || c.align_method === "gemini_manifest"`；
   - `kpiFielding.subEl` 更新為 `` `全場 ✦ 高精度定位 ${highPrecisionCount} 筆` ``。

#### [MODIFY] `web/vite-plugin-local-clips.ts`（P2 本機開發面板相容）

- 於本機開發伺服器外掛組裝 `clips_pipeline.py` 指令與參數驗證時，新增選填 `manifestMode`（允許值 `"auto" | "only" | "off"`，**預設 `"auto"`**），並顯式傳入 `--manifest-mode ${params.manifestMode}`；同步更新 `buildCommandPreview()`，確保本機介面選好 Whisper 模型與 ASR 模式按下執行時維持「有 Manifest 走 Track M、無 Manifest 自動跑本機三軌」，不因全域預設 `"only"` 而靜默略過。

---

### 元件 5：GitHub Actions 免 GPU 雙入口全自動整合 ＋ 雲端單鍵切回彈性保留

#### [MODIFY] `.github/workflows/sync-highlights.yml`（方案 2B 入口 A＋P0-2/P0-3 補強）

1. 新增 `actions/cache@v6` 快取 `data/raw_html`（與 `update-data.yml` 共用 `raw-html-v1-` 前綴，避免重複請求 `myscore.games`）。
2. `workflow_dispatch.inputs` 新增 `run_track_m_clips`（boolean，預設 **`true`**）與 `sync_youtube_sources`（boolean，預設 **`false`**，完賽當晚若 `update-data.yml` 尚未執行可勾選先同步原片配對），並將舊 `run_manifest_import` 預設值改為 **`false`**（防止再寫入 `[gemini_manifest]` 自動列至 `overrides.csv`）。
3. 於離線配對步驟依序執行（改跑 `export_pbp_review.py --all` 再接 `--sync-highlights`，確保新場次建立 Gameday HTML 且所有場次重繪逐打席 `&t=Xs` 秒數膠囊與 `✦` 星標）：
   ```bash
   if [ "${INPUT_SYNC_YOUTUBE_SOURCES:-false}" = "true" ]; then
     python -u src/youtube_sync.py
     python -u src/youtube_match.py
   fi
   python -u src/highlights_match.py
   if [ "${INPUT_RUN_TRACK_M_CLIPS:-true}" = "true" ]; then
     python -u src/clips_pipeline.py --manifest-mode only
   fi
   if [ "${INPUT_RUN_MANIFEST_IMPORT:-false}" = "true" ]; then
     python -u src/import_gemini_manifest.py data/gemini_manifests --apply --allow-empty
   fi
   if [ "${INPUT_RUN_TRACK_M_CLIPS:-true}" = "true" ]; then
     python -u src/export_pbp_review.py --all
   fi
   python -u src/export_pbp_review.py --sync-highlights
   python -u src/export_clips_json.py
   python -u src/verify.py
   python -u src/export_json.py
   ```
4. 維持 `data/gemini_manifests/`、`web/public/data/player-clips.json`、`web/public/gameday`、`data/review_pages` 之變更偵測與 `git add`（觸發 `deploy-pages` 部署）；若啟用 `sync_youtube_sources`，一併納入 `data/youtube_videos.json` 與 `data/youtube_match_mapping_report.csv`。

#### [MODIFY] `.github/workflows/update-data.yml`（方案 2B 入口 B＋P0-3 補強）

1. 安裝依賴擴充為 `pip install -r requirements-crawler.txt -r requirements-highlights.txt`（pip 快取鍵同步納入兩份檔案）。
2. 於 `run_pipeline.py` 前新增條件式雲端 Manifest 增量同步步驟：若 Secrets 具備 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`GOOGLE_REFRESH_TOKEN`、`GDRIVE_HIGHLIGHTS_FOLDER_ID`，自動執行 `python -u src/highlights_sync.py --manifests-only` 拉取雲端最新去敏 Manifest（若未設定 Secrets 或網路暫時異常僅印 `::warning::` 退回使用 Git 內既有 `data/gemini_manifests/`，絕不阻斷每日賽果同步）。
3. 於 `run_pipeline.py` 同步賽果與原片配對完成後，自動接續執行免 GPU Track M 步驟：
   ```bash
   python -u src/clips_pipeline.py --manifest-mode only
   python -u src/export_pbp_review.py --all
   python -u src/export_clips_json.py
   python -u src/export_json.py
   python -u src/verify.py
   ```
   *(涵蓋「先放 `pa_clips_manifest.json`、隔天早上 `09:41` 官網才公布文字紀錄」及「只上傳雲端忘記手動按入口 A」兩種情境，零等待自動補齊片段上線。)*
4. 更新 `detect`、`git add` 與無變更時的 `git checkout` 還原清單：一併納入 `data/gemini_manifests`、`web/public/data/player-clips.json`、`web/public/gameday`、`data/review_pages`（及 `data/player_clip_overrides.csv`），排除 `meta.generated_at` 進行實質差異比對。

#### [MODIFY] `scripts/modal_clips_scheduler.py` & `scripts/cloud_clips_update.py`（保留雲端彈性與單鍵切回 `auto` 支援）

1. **`scripts/cloud_clips_update.py`**：
   - `CloudUpdateConfig` 與 CLI 新增 `manifest_mode`，預設值匯入 `DEFAULT_MANIFEST_MODE`（`"only"`），並由 `_build_clips_cmd()` 透傳 `--manifest-mode` 至 `src/clips_pipeline.py`；
   - `inspect_pending_media_videos()`：當 `manifest_mode != "off"` 時，對已具合格 `data/gemini_manifests/{vid}.json`（或 `manifest_mode == "only"`）之影片豁免 `missing_scorebug`、`missing_asr` 與 `need_download`，避免誤觸 `yt-dlp --simulate` 預檢失敗；
   - `precache_unpublished_videos()`：跳過已存在 `data/gemini_manifests/{vid}.json` 之 Muse 影片，避免多餘 GPU OCR / Whisper 預熱。
2. **`scripts/modal_clips_scheduler.py`**：
   - `plan_modal_dispatch_work()` 新增 `manifest_eligible_vids: Optional[set[str]] = None`：凡位於 `manifest_eligible_vids` 的影片，即使缺 `video_timelines` / `transcripts` 亦絕不列入 `gpu_needed_video_ids` 與 `files_to_download`，徹底阻斷每日無限開 GPU 空轉迴圈；
   - 於 `cpu_image` 補裝 `requirements-crawler.txt`，當 `len(gpu_needed_video_ids) == 0 and len(align_needed_match_ids) > 0` 時直接走免 GPU 輕量 CPU 路徑；
   - 日常新比賽已由 GitHub Actions 雙入口免費完成，Modal 排程可暫停或維持 $0 待機；**未來若將 `DEFAULT_MANIFEST_MODE` 切回 `"auto"`，Modal 即自動接手無 Manifest 場次之三軌 GPU 備援**。

---

## 五、預計新增與修改檔案總表

| 動作 | 檔案路徑 | 變更重點 |
| :--- | :--- | :--- |
| `[NEW]` | `src/clips_manifest.py` | 純標準庫 Track M 核心引擎（`DEFAULT_MANIFEST_MODE="only"`、白名單去敏、跨片同半局拼合、晚開播豁免、`allow_partial_halves`、回傳 `(clips, skipped_halves)`、配對率門檻、開局/中繼投球判定與缺 `pa_enter_sec` 降標、物理空窗內插、同名時序消歧） |
| `[MODIFY]` | `src/import_gemini_manifest.py` | 共用純函式改由 `src/clips_manifest.py` 匯入；偵測原生 Track M 場次自動略過防止洗回 `manual_override` |
| `[MODIFY]` | `src/highlights_sync.py` | **基於 `0b5da3d` 加固**：寫入前呼叫 `sanitize_manifest_payload()` 去敏；多影片資料夾缺 `source` 拒猜 `src_vids[0]` |
| `[MODIFY]` | `src/clips_pipeline.py` | 預設 `--manifest-mode only`、`--since` 改 `default=None`（`only` 模式不截斷歷史補檔）、輕量 CI 安全匯入、`only` 模式候選 `match_ids` 預篩選與孤兒 Manifest `[WARN]`、區分純人工與自動列、`store_player_clips_to_db()` 保護 `skipped_halves` 不誤刪並允許覆寫舊自動殘留 `manual_override`、結尾輸出 `[PENDING_MANIFEST]` 清單 |
| `[MODIFY]` | `src/clips_vlm_fallback.py` | `PROTECTED_ALIGN_METHODS` 新增 `"gemini_manifest"` |
| `[MODIFY]` | `src/clips_asr.py` | 保護錨點清單納入 `"gemini_manifest"` |
| `[MODIFY]` | `src/audit_match_clips.py` | 對 `gemini_manifest` 豁免／降級 `RELIEVER_ENTRY_TOO_CLOSE`、`HALF_SWITCH_TOO_SHORT` 與開局投球／首棒守備 `< 10s` 之 `DUPLICATE_OR_STACKED_TIMESTAMP` |
| `[MODIFY]` | `src/export_clips_json.py` | 統計並輸出 `manifest_clips` 計數 |
| `[MODIFY]` | `src/export_pbp_review.py` | Gameday 膠囊支援 `gemini_manifest` `✦` 星標顯示 |
| `[MODIFY]` | `web/src/types/data.ts` | `ClipAlignMethod` 新增 `"gemini_manifest" \| "gemini_manifest_interp"`；`counts` 新增 `manifest_clips?` |
| `[MODIFY]` | `web/src/views/player-clips.ts` | 補齊中文 Tooltip、`.clip-pill--dual` 與 `✦` 星標，同步更新圖例 `legendEl` 與第 4 張 KPI 卡片標題／計數／副標 |
| `[MODIFY]` | `web/vite-plugin-local-clips.ts` | 顯式傳入 `--manifest-mode auto`（支援選填 `"auto" \| "only" \| "off"`）並更新指令預覽，確保本機開發面板三軌選項不失效 |
| `[MODIFY]` | `.github/workflows/sync-highlights.yml` | **方案 2B 入口 A＋P0-2/P0-3**：新增 `data/raw_html` 快取、`sync_youtube_sources`（預設 `false`）、`run_track_m_clips`（預設 `true`）、`export_pbp_review.py --all` ＋ `--sync-highlights` 完整重繪 Gameday、`run_manifest_import` 預設改 `false` |
| `[MODIFY]` | `.github/workflows/update-data.yml` | **方案 2B 入口 B＋P0-3**：安裝 `requirements-highlights.txt`、有 Secrets 時先跑 `highlights_sync.py --manifests-only`，每日 `09:41` 賽果同步後接續執行 `--manifest-mode only` 與 Gameday / `player-clips.json` 匯出並納管 `data/gemini_manifests` 提交 |
| `[MODIFY]` | `scripts/modal_clips_scheduler.py` | `manifest_eligible_vids` 阻斷缺三軌快取無限開 GPU；`cpu_image` 安裝爬蟲依賴提供免 GPU 輕量路徑（保留切回 `auto` 彈性） |
| `[MODIFY]` | `scripts/cloud_clips_update.py` | 預設匯入 `DEFAULT_MANIFEST_MODE` 並透傳 `--manifest-mode`；豁免 Manifest 影片之 `yt-dlp` 預檢與 GPU 預熱 |
| `[NEW]` | `tests/test_clips_manifest.py` | Track M 完整離線單元與整合測試（涵蓋演算法邊界、輕量 CI 安全匯入、`only`/`auto` 切換、`skipped_halves` 防誤刪、舊 `manual_override` 殘留升級、跨年度無 `--since` 截斷、孤兒告警與 `[PENDING_MANIFEST]`、開局投手降標、審核規則 7 豁免與零三軌斷言） |
| `[MODIFY]` | `tests/test_highlights_sync.py` | 擴充白名單欄位去敏（剝除未遮罩聽寫欄位且維持原檔 MD5 冪等）與多影片資料夾缺 `source` 拒猜測試 |
| `[MODIFY]` | `tests/test_modal_clips_scheduler.py` | 擴充 `manifest_eligible_vids` 缺三軌快取不開 GPU、不下載 MP4 及全命中時走輕量 CPU 路徑測試 |
| `[MODIFY]` | `tests/test_cloud_clips_update.py` | 擴充 `--manifest-mode` 預設／透傳、Manifest 豁免 `yt-dlp` 預檢與跳過 `precache_unpublished_videos` 測試 |
| `[MODIFY]` | `web/src/__tests__/` *(選配)* | 若既有外掛測試涵蓋 `vite-plugin-local-clips.ts`，同步擴充 `--manifest-mode` 參數驗證 |
| `[MODIFY]` | `IMPLEMENTATION_PLAN_MANIFEST_FAST_TRACK.md` | 本審核定稿 v2.1 實行計畫文件 |

---

## 六、驗證與測試計畫（Verification Plan）

### 1. Automated Tests（自動化測試與強制驗證閘道）

1. **新增與既有 Python 離線單元測試（全部必過）**：
   ```powershell
   .venv\Scripts\pytest.exe tests/test_clips_manifest.py tests/test_highlights_sync.py tests/test_import_gemini_manifest.py tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_modal_clips_scheduler.py tests/test_cloud_clips_update.py
   ```
   - `tests/test_clips_manifest.py` 必測情境：
     - **白名單去敏**：`sanitize_manifest_payload()` 正確剝除 `asr_text`、`raw_transcript`、`notes` 等非白名單欄位；
     - **打擊／守備**：含與無 `batter_enter_sec` 減 5s、PA 附帶守備減 5s、非 PA 事件命中 `non_pa_event_anchors`；
     - **物理空窗內插與跨半局邊界**：漏切 PA 與未命中非 PA 夾擠於 `[left_pa.pa_span_end, right_pa.pa_span_start]`，外側 `±25s` 外推被相鄰半局邊界夾住不倒置；
     - **投球開局／續投／中繼與降標（P2-2）**：`event_index=1` 為守備異動導致開局投手 `st_idx=2`（`prev_pas == []`）、跨局續投無換投列（`>= st_idx` 命中首名打者）、首局標「先發」次局標「登板」、中繼換投三種分支，以及開局投手首棒**無 `batter_enter_sec`** 時標記為 `gemini_manifest_interp` / `medium`（有則維持 `gemini_manifest` / `high`）；
     - **跨片同半局拼合**：Part 1 / Part 2 斷在半局中間時無縫拼合並各自綁定正確 `video_id`，重疊打席僅配對一次；
     - **晚開播與配對率門檻**：開局缺 `1上` 且首命中 `<= 120s` 時標 `pre_broadcast` 放行；單半局 `1/8` 低配對率安全回傳 `False`；
     - **`only` vs `auto` 單鍵切回行為測試**：驗證 `manifest_mode="only"` 下無 Manifest 場次被 `[SKIP]` 且不觸發三軌、中途斷線漏錄半局場次可局部產出已收錄半局片段（`allow_partial_halves=True`）；`manifest_mode="auto"` 下無 Manifest 或中途漏錄半局場次自動回退三軌（`allow_partial_halves=False`）；
     - **`skipped_halves` 入庫防誤刪測試（P0-1）**：驗證 DB 既有三軌片段（如單場臨時跑 `auto` 補齊之漏錄半局，或雙段影片尚未出 Manifest 之 Part 2 半局）在重跑 `--manifest-mode only` 時，未被收錄之 `skipped_halves` 既有片段 100% 保留不被 `stale_ids` 刪除；
     - **歷史 `[gemini_manifest]` 舊 `manual_override` 殘留升級測試（P2-1）**：驗證 DB 原有 `manual_override`（對應 `overrides.csv` 中 `[gemini_manifest]` 自動列）在 Track M 重跑後可順利覆寫升級為 `gemini_manifest` 與 `gemini_manifest_interp`，而純人工列仍維持最高優先級 `manual_override`；
     - **`only` 模式跨年度無 `--since` 截斷、未配對告警與 `[PENDING_MANIFEST]` 測試（P0-3 / P1-1 / P1-2）**：驗證 `2026-07-05`（`< 2026-10-01`，如 `match_id=97`）歷史場次在 `manifest_mode="only"` 且未傳 `--since` 時自動納入；無 `match_videos` 之孤兒 Manifest 印出 `[WARN]`；已配對原片與文字紀錄但無片段之待補場次印出 `[PENDING_MANIFEST]`；
     - **候選 `match_ids` 預篩選測試**：驗證 `manifest_mode="only"` 且未指定 `match_ids` 時，若 `manifests_by_vid` 為空則 0 次呼叫 `fetch_and_parse_matches()`，若非空僅傳入關聯 `video_id` 之候選 `match_ids`；
     - **輕量無 `cv2`/`numpy`/`faster_whisper` 環境匯入測試**：以 `monkeypatch` 模擬移除重型套件，斷言 `src/clips_manifest.py` 與 `src/clips_pipeline.py --manifest-mode only` 皆可正常匯入並執行完成；
     - **同名球員消歧**：同半局兩位同名選手漏切 1 位時依相鄰錨點時序比例消歧；
     - **覆寫隔離與單調性保護**：Track M 場次略過 `overrides.csv` 的 `[gemini_manifest]` 舊自動列，但純人工微調列仍具最高優先級；Stage 1/2/3 與 `propagate_manual_anchors` 不會將 `gemini_manifest` 降級為 `asr_half_interp` / `low`；
     - **審核規則 7 豁免測試（P2-2）**：驗證開局投球與首棒短打席守備相差 `< 10s` 且為 `gemini_manifest` 時，`audit_match_clips.py` 不觸發 `DUPLICATE_OR_STACKED_TIMESTAMP` 假黃燈；
     - **零三軌斷言**：monkeypatch 斷言命中 Track M 時 `ensure_scorebug_scans`、`refine_clips_with_asr`、`refine_clips_with_vlm_fallback` 呼叫次數皆為 `0`；
     - **防逆向覆寫**：`import_gemini_manifest.py` 遇已為 `gemini_manifest` 之場次自動略過。
   - `tests/test_highlights_sync.py` 擴充：驗證去敏後仍以原檔 `md5Checksum` 判斷未異動跳過；多影片資料夾缺 `source` 時印警告不寫入錯誤 `{video_id}.json`。
   - `tests/test_modal_clips_scheduler.py` 與 `tests/test_cloud_clips_update.py` 擴充：驗證缺 `video_timelines`/`transcripts` 但具合格 Manifest 之影片不開 GPU、不下載 MP4、不觸發 `yt-dlp` 預檢、不跑 GPU 預熱，且預設 `manifest_mode` 與 `DEFAULT_MANIFEST_MODE` 一致。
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

1. **Google Drive API 乾跑與去敏同步實測**：
   - 執行 `.venv\Scripts\python.exe src/highlights_sync.py --manifests-only --dry-run`，確認列出雲端 `highlights/` 下各場子資料夾之 `pa_clips_manifest.json` 與對應 `video_id`。
   - 執行 `.venv\Scripts\python.exe src/highlights_sync.py --manifests-only`，檢查寫入之 `data/gemini_manifests/{video_id}.json` 不含非白名單欄位（無未遮罩聽寫文字），且重複執行全數跳過。
2. **單場免三軌與預設 `only` 模式實測驗證（如 `match_id=157`）**：
   - 執行 `.venv\Scripts\python.exe src/clips_pipeline.py --match-ids 157 --parse-only`（不加參數即為預設 `only`），確認秒數級完成（完全跳過 OCR / ASR / VLM），歷史 `[gemini_manifest]` 自動覆寫列未蓋掉原生 `gemini_manifest` 標籤，且純人工微調列仍正常生效。
   - 檢視 Gameday 網頁與前端第五頁籤，確認 `✦` 星標、Tooltip「Gemini 逐打席精華時間軸精準鎖定」、圖例與第 4 張 KPI 卡片文案與計數皆正確。
3. **GitHub Actions 免 GPU 雙入口與本機開發面板驗證**：
   - 手動觸發 `sync-highlights.yml`（入口 A），確認同步去敏 Manifest 後直接產出片段、**Gameday HTML 已建立且逐打席 `&t=Xs` 秒數膠囊與 `✦` 星標已即時重繪**，並觸發 `deploy-pages`（無須啟動 Modal 或上傳整場原片）。
   - 確認 `update-data.yml`（入口 B）在具備 Google Drive OAuth Secrets 時會先增量拉取最新去敏 Manifest，並正常接續 Track M 更新。
   - 開啟本機 `vite-plugin-local-clips.ts` 開發面板，確認指令預覽與執行參數皆顯式帶入 `--manifest-mode auto`，無 Manifest 場次仍可正常走本機三軌。

---

## 七、潛在風險與防呆清單

- **風險 1：舊版 Manifest 缺 `official_batter` 且打席數不符，或新版配對率過低**  
  → `check_game_manifest_eligibility()` 嚴格檢查（舊版全等、新版單半局 `>= 50%` 或未配對 `<= 2` 且全場 `>= 75%`）；`only` 模式下略過不寫入錯位資料，切回 `auto` 模式即自動回退三軌。
- **風險 2：直播中途斷線漏錄中間／尾段半局**  
  → 預設 `only` 模式啟用 `allow_partial_halves=True`，漏錄半局印 `[WARN]` 略過、已收錄半局仍照常產出精準 `gemini_manifest` 片段；切回 `auto` 模式則改為整場回退三軌補齊。
- **風險 3：GitHub Actions 未安裝 `cv2`/`numpy`/`faster-whisper` 導致匯入失敗**  
  → `src/clips_manifest.py` 為純標準庫模組，且 `src/clips_pipeline.py` 對三軌模組採 Guarded Imports，免 GPU CI 環境可直接零額外依賴秒速執行。
- **風險 4：Manifest 夾帶主播未遮罩真名進入 Git**  
  → 寫入前強制經過 `sanitize_manifest_payload()` 白名單過濾；`manifest_index.json` 保留原檔 MD5 不影響增量同步。
- **風險 5：歷史 `player_clip_overrides.csv` 中的 `[gemini_manifest]` 自動列蓋掉 Track M 標籤**  
  → `apply_manual_overrides()` 對 Track M 場次略過 `[gemini_manifest]` 自動列，且 `sync-highlights.yml` 預設關閉 `run_manifest_import`、`import_gemini_manifest.py` 遇原生 Track M 場次自動略過。
- **風險 6：未來切回 `auto` 時 Modal 每日排程陷入無限開 GPU 空轉**  
  → `plan_modal_dispatch_work()` 透過 `manifest_eligible_vids` 豁免缺三軌快取影片，全命中時改走免 GPU 之輕量 CPU 路徑。
- **風險 7：海盜內戰（白隊 vs 黑隊，同一 `video_id` 對應兩個 `match_id`）**  
  → 快取以 `video_id` 索引，兩個 `match_id` 各自依自身的 `pirate_side` 從同一份 `{video_id}.json` 獨立生成打擊／投球／守備片段，互不干擾。
- **風險 8：多段影片共用資料夾且 Manifest 缺 `source`、或已移入 `uploaded/` 之場次**  
  → `list_drive_manifest_files()` 獨立於影片狀態掃描母資料夾；`_resolve_manifest_video_id()` 在 `len(src_vids) > 1` 時拒絕猜測並印警告略過。
- **風險 9（P0-1）：`allow_partial_halves=True` 撞上 `store_player_clips_to_db()` 的 `stale_ids` 刪除機制**  
  → 雙段直播只先出 Part 1 Manifest，或單場手動跑 `--manifest-mode auto` 補齊漏錄半局後隔日 CI 重跑 `--manifest-mode only` 時，原本會把未涵蓋半局整批刪除。已補強由 `align_game_from_manifests()` 回傳 `skipped_halves` 並傳入 `preserved_halves_by_match`，`stale_ids` 嚴禁刪除 `skipped_halves` 內的任何既有 DB 紀錄。
- **風險 10（P0-2）：入口 A（`sync-highlights.yml`）僅執行 `--sync-highlights` 未重繪 Gameday 逐打席膠囊**  
  → `sync_gameday_highlights()` 僅以 Regex 修補既有 HTML 導覽列精華按鈕，不會建立新場次 HTML 或重繪 `&t=Xs` 秒數膠囊與 `✦` 星標。已補強於 `run_track_m_clips=true` 時執行 `export_pbp_review.py --all` 再接 `--sync-highlights`。
- **風險 11（P0-3）：原片 `match_videos` 尚未入庫或雲端 Drive 未自動拉取造成雙入口時間差斷鏈**  
  → 入口 B（`update-data.yml`）補跑條件式 `highlights_sync.py --manifests-only`（失敗僅警告不阻斷賽果同步）；入口 A 新增選配 `sync_youtube_sources` 供完賽當晚搶先同步原片配對；且 `clips_pipeline.py` 對查無 `match_videos` 之孤兒 Manifest 明確印出 `[WARN]`。
- **風險 12（P1-1 / P1-2）：上游 Gemini VM 單點依賴導致靜默零片段，與預設 `--since 2026-10-01` 截斷歷史補檔（如 `match_id=97`）**  
  → `clips_pipeline.py` 的 `--since` 改為 `default=None`（`only` 模式未顯式傳 `--since` 時不套用 `2026-10-01` 截斷，以 `manifests_by_vid` 白名單反查涵蓋所有歷史與當季場次），並於管線結尾固定輸出 `[PENDING_MANIFEST]` 待補場次與退件對帳摘要，杜絕無聲漏場。
- **風險 13（P2-1 / P2-2）：DB 104 筆舊 `manual_override` 殘留升級卡死、開局投手無 `pa_enter_sec` 誤差、審核規則 7 假黃燈與本機開發面板失效**  
  → `store_player_clips_to_db()` 對 `manifest_match_ids` 且新列非人工覆寫者直接覆寫 DB 舊 `manual_override` 殘留列（真純人工列已由 `apply_manual_overrides()` 標回 `manual_override`）；開局投手缺 `pa_enter_sec` 改標 `gemini_manifest_interp` / `medium`；`audit_match_clips.py` 一併豁免／降級開局投球與首棒守備 `< 10s` 之 `DUPLICATE_OR_STACKED_TIMESTAMP`；`web/vite-plugin-local-clips.ts` 顯式傳入 `--manifest-mode auto` 維持本機三軌體驗。
