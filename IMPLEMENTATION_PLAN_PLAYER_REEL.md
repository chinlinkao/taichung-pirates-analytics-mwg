# Phase 5 (v3.2) 私有版 Statcast 全功能實作計畫（含獨立第 6 分頁與投球／守備全收錄）

> **更新日期**：2026-12-24  
> **版本狀態**：v3.2（含 Phase 2.5：獨立第 6 分頁「跨場影音精華 & 挑片」＋ 投球／守備全收錄與雙層體積閘道；原 v2.0 已依 [REVIEW_PHASE5_FOR_AGY.md](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/REVIEW_PHASE5_FOR_AGY.md) 完成全部 P0/P1/P2 修訂）  
> **依據規格**：[phase_5_v3_1_statcast_player_reel_spec.MD](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/phase_5_v3_1_statcast_player_reel_spec.MD)  
> **核心實作順序（已修正依賴倒置 B-1）**：
> - **Phase 1（MVP 最小可行閉環）**：**M0（契約、名冊與隱私閘道）→ M1（雙索引與時長側車管線）→ M2（跨場個人精華產生器核心）**
> - **Phase 2（前端聯動與自動化）**：**M3（戰情看板 FSM 跨場連播抽屜與挑片車）→ M4（YouTube 批次章節同步與回填）＋ CI 整合**
> - **Phase 2.5（v3.2 獨立分頁與攻守投全收錄）**：**M5（無碰撞守位 clip_id、投球／守備全歸戶、欄位瘦身與雙層體積閘道）→ M6（獨立第 6 分頁「跨場影音精華 & 挑片」、雙層角色／事件篩選與去重防呆）**
> - **Phase 3（按需規模化擴展）**：`--hwaccel` 硬體編碼選配、`GDriveAPIBackend`、超 200 場觸發黃燈時按球季分片索引、`--prune-cache`

---

## 一、目標說明與非功能性約束（NFR）

在既有「台中小海盜棒球數據庫（GitHub Pages 靜態 Vanilla TypeScript SPA ＋ Python/SQLite 自動化管線 ＋ Google Drive 97 場單打席切片與 92 支賽事精華影片）」基礎上，打通「**影音雙索引 → 靜態看板跨場連播與挑片 → 本地轉播級個人精華產出 → YouTube 逐打席章節自動同步**」全閉環，並嚴格滿足以下約束：

- **零月費與純靜態承載**：沿用 GitHub Pages ＋ GitHub Actions ＋ YouTube Data API v3 免費配額 ＋ 本機 Windows 算力；針對手機端（iOS Safari / Android Chrome / LINE WebView 佔比 >60%）強化播放與操作體驗。
- **體積與載入性能**：v3.1 純打擊基準為 `web/public/data/highlights_index.json` 未壓縮 **`<= 500 KB`**（gzip `<= 100 KB`）；v3.2 納入投球與守備全收錄後，改採「**零損失欄位瘦身 ＋ 雙層體積閘道**」（**黃燈警示** `> 1,024 KB` 或 gzip `> 180 KB`；**紅燈硬上限** `<= 2,048 KB` 且 gzip `<= 300 KB`），仍維持非同步載入不阻塞 `pirates.json` 首次渲染，缺失時優雅降級零報錯。
- **未成年球員隱私紅線（P0）**：目標對象包含 U8/U10/U12 國小學童，所有公開檔案、YouTube 說明欄與 Git 歷史**零容忍洩漏真實姓名與雲端／本機內部路徑**，以自動化隱私稽核腳本作為強制 CI 閘道。
- **既有系統零回歸**：絕不修改 `src/clips_scorebug.py`、`src/clips_pipeline.py`、`data/pirates.db` 既有 Schema，100% 保留既有五大分頁與 `web/public/data/player-clips.json`。

---

## 二、Phase 0 倉庫實測盤點與四項未知項核對結果

已完成前後端程式、`data/pirates.db`、`data/gemini_manifests/`、`data/highlight_videos.json`、`src/highlights_merge.py`、Google Drive（`G:\我的雲端硬碟\pirates_baseball\highlights` 與 `gdrive:`）及執行環境實測：

| 盤點面向 | 本專案實測現況 | 本計畫對齊設計 |
| :--- | :--- | :--- |
| **前端技術棧與主題** | Vite 6 + Vanilla TypeScript（嚴禁 React/Vue）；靜態資料在 `web/public/data/`；亮暗色以 `<meta name="color-scheme">` ＋ `web/src/styles/tokens.css` 驅動；含 `.skip-link` → `#main-content`；`web/index.html` 與 `deploy-web.yml` **無阻擋 YouTube 內嵌之嚴格 CSP 或 `no-referrer`** | 全部新增元件採原生 TypeScript ＋ MWG 規範，100% 沿用 `tokens.css` 變數；索引檔輸出至 `web/public/data/highlights_index.json` |
| **Box Score 顆粒度** | SPA 看板（`opponents` / `clips` / `player`）為**單場彙總列**；`web/public/gameday/*.html` 為**逐打席（PA-by-PA）**文字紀錄頁 | 在 SPA 單場列掛載「▶ N」徽章開啟側邊影音抽屜並列出該場打席切片；在 `player` 頁掛載「年度個人精華卡」＋「跨場影音精華 & 挑片車」；`gameday/*.html` 完整保留 |
| **既有影片與合併行為** | 已有 92 支單場賽事精華（`highlight_videos`，涵蓋 96 場）與 `player-clips.json`（4.25 MB，指向原比賽直播）；實測 **`src/highlights_merge.py` 採純 `ffmpeg -f concat -c copy`，無插入片頭／片尾／轉場（基準偏移 = `0.0s`）** | `highlights_index.json` 優先索引 `highlight_videos` 實測累計秒數 `t`/`d`（缺漏場次以 `video_source: "raw"` 回退原片），並於存在 `uploaded/<folder>.mp4` 時比對總長漂移（`> 2.0s` 發 `DURATION_DRIFT_WARN`） |
| **球員主鍵與重複打席** | `data/pirates.db` 共 268 位球員，主鍵全為 `player_uid`（`{masked_name}_{birth_ym}`），有 **17 組同名不同人**；實測 `player_video_clips` 重複 `(match, inn, side, ev_idx)` = `0`、`match_events` 含「代打」= `0`、manifest 重複 `(pa_id, pa_index)` = `0`（最大 `pa_index=72`） | 全系統以 `player_uid` 為唯一鍵，嚴格排除 `coach_pitch_888` 與教練拋打；鎖定不可變 `clip_id` 契約（並預留同 PA 換代打 `_B{seq}` 與角色後綴擴充規則） |
| **真實切片結構（4 型態）** | 實測 97 個雲端資料夾存在：① 單打席獨立檔（`part01_PA01.mp4`）、② 超長拆分（`PA03a.mp4` + `PA03b.mp4`，`split_subpart: true`）、③ 多打席合併（`PA_01-PA_03.mp4`、`PA20-PA21.mp4`）、④ 整場精華（`uploaded/<folder>.mp4`）；多數來源規格為 `1280x720, 30fps, aac 44100Hz stereo` | 實作統一 **Segment Resolver** 自動處理 4 種結構；其中 ③④ 強制採 **frame-accurate 轉碼裁切**（杜絕 `-c copy` GOP 偏移），統一原子快取至 `.cache/player_reel/raw/<clip_id>.mp4` |
| **執行環境與濾鏡實測** | Python 3.14.5（`.venv`）、`ffmpeg 9.0.2-full_build`（**實測確認內建 `zscale`、`tonemap`、`loudnorm`、`anullsrc`、`libx264`**）、`rclone 1.76.0`（`gdrive:`）、本機掛載 `G:\我的雲端硬碟\pirates_baseball\highlights`（97 場）、`.env` 含雙 Token OAuth；系統具 `msjhbd.ttc` | Phase 1 務實精簡（Right-Sizing）：儲存實作 `LocalMount` + `Rclone`（抽象介面預留 `GDriveAPIBackend` 至 Phase 3）；轉碼以穩定 `libx264` ＋ `showcase` 預設 `1080p30`（保留 `--fps 60` 選配，硬體加速延至 Phase 3） |

---

## 三、已鎖定之架構決策與待確認事項

依審核裁決建議，本計畫預設採用以下 4 項收斂決策（開工前請確認無異議）：

1. **Fast 與 Showcase 規格（ADR-02）**：`--mode fast` 同規格 `-c copy` 必須通過**強化指紋檢查**（含 `tbn`、`sar`、`avc1`、`|dur_v - dur_a| <= 50ms`、`|start_time| <= 50ms`），不通過則標準化轉碼；`--mode showcase` 預設 **`1080p30` ＋ `libx264` ＋ 2-pass `loudnorm`**（保留 `--fps 60` 選配；硬體加速 `--hwaccel` 延至 Phase 3）。
2. **未成年隱私防線（H-5）**：公開產物與預設字幕一律使用遮罩姓名，本機私用真名覆寫檔 `config/roster_mapping.local.yaml` 列入 `.gitignore` 並以 `--display-name local` 啟用；新增 `scripts/check_privacy_hygiene.py` 執行 `git ls-files` 黑名單檢查與公開產物反向真名掃描。
3. **`highlights_index.json` 與 `player-clips.json` 分工**：`highlights_index.json` 專責跨場連播抽屜與挑片車（優先 `highlight_videos`，缺漏回退 `raw`），與既有 `player-clips.json` 共用 `match_id`/`player_uid` 主鍵並於索引建置時輸出覆蓋率交叉檢核報告；既有五大分頁與外開連結零變更。
4. **P3 章節回填與單一寫入責任**：僅更新我方頻道 `highlight_videos`；`data/yt_chapter_backfill_state.json` 納管 Git（強制 `sort_keys=True, indent=2`），規範歷史回填採「本機手動執行後立即 `git push`」、CI 僅由 `highlights_sync.py` 追加新場次以避免併發衝突。

---

## 四、強制鎖定之核心資料契約（Schema Contracts）

### 4.1 不可變 `clip_id` 契約（解決 B-3）
所有跨模組引用（`highlights_index.json`、`private_clip_catalog.json`、`reel_recipe.json`、挑片車 `localStorage`）皆以確定性 `clip_id` 錨定：
- **標準打擊打席（主形態）**：`{match_id}_PA{pa_index:02d}`（例：`157_PA05`）。
- **同打席換代打例外**：`{match_id}_PA{pa_index:02d}_B{seq}`（`seq` 從 2 起編）。
- **同打席附帶非打擊角色（投球／守備）**：
  - 投球：`{match_id}_PA{pa_index:02d}_pitching`。
  - 守備（無守位向下相容）：`{match_id}_PA{pa_index:02d}_defense`。
  - 守備（帶純 ASCII 守位代碼防碰撞，解決同打席多野手實測 298 筆撞鍵）：`{match_id}_PA{pa_index:02d}_defense_F{1..9}`（`投→F1`、`捕→F2`、`一→F3`、`二→F4`、`三→F5`、`游→F6`、`左→F7`、`中→F8`、`右→F9`，例如 `157_PA05_defense_F6` 與 `157_PA05_defense_F3`），避免海盜內戰或同場同打席多角色鍵值碰撞。
- **非 PA 事件（盜壘阻殺、牽制、本壘觸殺等）**：`{match_id}_EV{inning}{T|B}_{event_index:02d}_{role}`。
- **紅線禁用**：嚴禁使用 SQLite `AUTOINCREMENT id`、陣列流水號或中文姓名作為 `clip_id`。

### 4.2 公開時長側車檔 `data/segment_durations_manifest.json`（進 Git，解決 B-2）
徹底根治本機與 GitHub Actions `--offline-public-only` 產出秒數不一致問題：
```json
{
  "schema_version": "1.0",
  "updated_at": "2026-12-23T16:00:00Z",
  "games": {
    "157": {
      "uploaded_total_duration_s": 842.35,
      "timing_confidence": "exact",
      "segments": {
        "part01_PA01.mp4": { "duration_s": 18.42, "size_bytes": 4192011 },
        "PA03a.mp4": { "duration_s": 14.10, "size_bytes": 3201188 },
        "PA03b.mp4": { "duration_s": 11.85, "size_bytes": 2690441 }
      }
    }
  }
}
```
- `segments` 鍵名嚴格僅允許**相對檔名（basename）**，零路徑、零個資。
- 鍵名固定排序輸出（`sort_keys=True, indent=2`）；CI 執行 `--offline-public-only` 直接重用此檔計算 `t`/`d`，確保本機與 CI 產出 `highlights_index.json` **100% 位元一致**；缺漏場次才退回 manifest 估算並標記 `timing_confidence: "estimated"`。

### 4.3 `reel_recipe.json` v1.1（解決 H-3 多球員混選）
```json
{
  "schema_version": "1.1",
  "created_at": "2026-12-23T16:05:00Z",
  "scope": "player",
  "player_uid": "蔡〇宇_2015-11",
  "title": "2026 年度個人長打精華",
  "subtitle": "台中小海盜 U10",
  "mode": "showcase",
  "aspect": "16:9",
  "fps": 30,
  "loudnorm": true,
  "include_intro": true,
  "include_outro": true,
  "overlay": true,
  "clip_ids": [
    "157_PA02",
    "162_PA05"
  ]
}
```
- `models.py` 同時向下相容 `schema_version: "1.0"` 與 `player_id` 別名。
- `scope: "player"` 時 `player_uid` 必填；跨球員混選（例如自 `opponents` 頁挑整場團隊精華）自動輸出 `scope: "mixed"`、`player_uid: null`，`graphics.py` 片頭卡自動切換為「團隊／精選合輯版型」。

---

## 五、系統總體架構與 YouTube IFrame 連播狀態機

### 5.1 修正後實作與資料依賴流（M0 → M1 → M2 → M3 → M4）

```mermaid
flowchart TD
    subgraph M0["M0: 契約、名冊與隱私閘道"]
        Models["tools/player_reel/models.py<br/>ClipId 契約 + ReelRecipe v1.1"]
        Cfg["config/roster_mapping.yaml<br/>+ reel_presets.yaml + player_reels.yaml"]
        Hygiene["scripts/check_privacy_hygiene.py<br/>git ls-files + 反向真名掃描"]
    end

    subgraph M1["M1: 雙索引與時長側車管線"]
        Builder["scripts/build_highlights_index.py"]
        DurManifest["data/segment_durations_manifest.json<br/>(純數值時長側車，進 Git)"]
        PubIdx["web/public/data/highlights_index.json<br/>(<=500KB，零個資/零路徑，進 Git)"]
        PrivCat["data/private_clip_catalog.json<br/>(4種切片定位，.gitignore)"]
        Unmatched["outputs/reels/unmatched_names.csv"]
    end

    subgraph M2["M2: 跨場個人精華產生器 (消費真實 Catalog)"]
        Storage["storage.py (LocalMount + Rclone)<br/>原子快取 + Frame-accurate Multi-PA 裁切"]
        Media["probe.py + transcoder.py + graphics.py<br/>統一 tbn / 視音等長 / 2-pass loudnorm / Pillow PNG"]
        Assembler["assembler.py + chapters.py + logging_utils.py<br/>Atomic Output + ffprobe 最終驗收"]
    end

    subgraph M3["M3: SPA 戰情聯動與挑片車 (web/)"]
        Store["highlights-store.ts + 版本化 localStorage"]
        Player["youtube-player.ts (FSM + 250ms 守衛 + iOS 降級)"]
        Drawer["highlight-drawer.ts (&lt;dialog&gt; close 同步暫停)"]
        Cart["reel-cart.ts (player/mixed scope + 純ASCII配方檔)"]
    end

    subgraph M4["M4: YouTube 章節同步 (批次 Read + 安全 Write)"]
        BatchCheck["videos.list 50筆批次讀取 + 片長校驗"]
        ChapGuard["chapters.py (&lt;&gt; 清洗 + 手動時間戳防撞 + &gt;=1h 格式)"]
        Sync["scripts/sync_yt_chapters.py + src/highlights_sync.py<br/>單一寫入責任 + 403 quotaExceeded 即停"]
    end

    M0 --> M1
    Builder --> DurManifest
    DurManifest -. "CI --offline-public-only 重用" .-> Builder
    Builder --> Hygiene
    Hygiene --> PubIdx
    Builder --> PrivCat
    Builder --> Unmatched

    PrivCat --> M2
    PubIdx --> M3
    Cart -. "下載 reel_recipe_*.json" .-> M2
    PrivCat --> M4
    DurManifest --> M4
```

### 5.2 YouTube IFrame 跨場連播有限狀態機（FSM，供 `youtube-player.ts` 實作）

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LOADING_API : 開啟抽屜並播放佇列
    LOADING_API --> LOADING_CLIP : API Ready
    LOADING_API --> FALLBACK_LINK : 載入逾時(>8s) / 離線

    LOADING_CLIP --> PLAYING : YT.PLAYING (啟動 250ms 守衛)
    LOADING_CLIP --> AUTOPLAY_BLOCKED : >1.8s 停在 CUED/UNSTARTED (iOS Safari)
    LOADING_CLIP --> CLIP_ERROR : YT onError (100/101/150)

    AUTOPLAY_BLOCKED --> PLAYING : 使用者點擊播放器 / 點擊「繼續播放」
    PLAYING --> PAUSED : 使用者暫停 / 抽屜觸發 native close 事件
    PAUSED --> PLAYING : 使用者繼續播放

    PLAYING --> ADVANCING : currentTime >= clipEnd - 0.1s (autoAdvance=ON)
    PLAYING --> QUEUE_DONE : 最後一球結束
    CLIP_ERROR --> ADVANCING : 連續錯誤 < 3 (標記不可播並跳下一球)
    CLIP_ERROR --> CIRCUIT_OPEN : 連續錯誤 >= 3 (斷路停止跳轉，顯示外開連結)

    ADVANCING --> LOADING_CLIP : 跨影片(loadVideoById) 或 同影片(seekTo)
    PAUSED --> IDLE : 關閉抽屜 (清除 timer，保留索引)
```

---

## 六、分階段詳細實作規劃（Proposed Changes）

---

### Phase 1（MVP 最小可行穩定閉環）：`M0 + M1 + M2`

#### M0：契約、設定檔、`.gitignore` 與隱私稽核閘道

- **[NEW] `docs/phase_5_discovery_notes.md`**：記錄 Phase 0 倉庫與環境盤點實測結論、17 組同名選手清單、4 種切片結構與四項未知項核對結果。
- **[NEW] `config/roster_mapping.yaml`**：由 `data/pirates.db` 自動產生（僅含 `player_uid`、遮罩名、出生年月、歷年背號、參賽年份與組別，排除 `coach_pitch_888` 與教練拋打）。
- **[NEW] `config/player_reels.yaml`**：選填年度成片登記表（匯入公開索引 `players[uid].reels[]`）。
- **[NEW] `config/reel_presets.yaml`**：色票（海盜深藍 `#0F172A`、海盜金 `#F59E0B`、高對比白 `#F8FAFC`）、`template_version: "1.0"`（納入標準化快取鍵）、跨平台 CJK 粗體字體搜尋鏈（優先 `assets/fonts/NotoSansTC-Bold.ttf` → Windows `msjhbd.ttc`/`msjh.ttc` → macOS `PingFang.ttc` → Linux `NotoSansCJK`）、片頭／片尾秒數（`3.0s`）、Lower-Third 安全邊距與 `CANONICAL_SPEC`（預設 `1080p30`、`video_track_timescale=30000`、`yuv420p`、`bt709`、`aac 48000Hz 2ch 192k`）。
- **[NEW] `tools/player_reel/__init__.py` & `tools/player_reel/models.py`**：以 Pydantic v2 鎖定 `make_clip_id()`、`SegmentRef`、`MediaSpec`、`ClipRecord`、`ReelRecipe`（v1.1，相容 v1.0）、`ProbeFingerprint`、`SkippedClip`、`ChapterEntry`、`PlacedClipReport`、`BuildReport`。
- **[NEW] `tools/player_reel/roster.py`**：`generate_roster_from_db()`、`RosterRegistry.load()`（合併公開與本機私用覆寫）、`resolve_player()`（命中多筆同名強制拋出 `AmbiguousPlayerError`）、`extract_local_real_names()`（供隱私閘道反向掃描）。
- **[NEW] `tools/player_reel/logging_utils.py`**：結構化 JSONL 日誌（`outputs/reels/logs/run_<run_id>.jsonl`，欄位含 `ts/run_id/module/stage/clip_id/match_id/backend/cache_hit/encoder/duration_ms/status/error_code/detail`）與核心指標摘要格式化。
- **[NEW] `scripts/check_privacy_hygiene.py`**（解決 H-5）：
  1. 執行 `git ls-files` 黑名單斷言：禁止 `data/private_clip_catalog.json`、`config/roster_mapping.local.yaml`、`outputs/reels/**`、`.cache/player_reel/**` 進入追蹤；
  2. 掃描公開產物（`web/public/data/highlights_index.json`、`data/segment_durations_manifest.json`、`config/roster_mapping.yaml`、`data/yt_chapter_backfill_state.json`）：禁止出現 `G:\`、`C:\`、`gdrive:`、`drive_file_id`、`coach_pitch_888`，並動態比對本機 `roster_mapping.local.yaml` 真名清單斷言零命中；違規直接 **Exit 1**。
- **[MODIFY] `.gitignore`**：
  ```gitignore
  # Phase 5 公開產物與側車檔納管；私有目錄、私用名冊與快取成品禁止推上 GitHub
  !web/public/data/highlights_index.json
  !data/segment_durations_manifest.json
  !data/yt_chapter_backfill_state.json
  data/private_clip_catalog.json
  config/roster_mapping.local.yaml
  .cache/player_reel/
  outputs/reels/
  ```

---

#### M1：雙索引與時長側車建置管線（`scripts/build_highlights_index.py`）

- **[NEW] `tools/player_reel/catalog.py`**：
  - `normalize_event_type()`、`parse_rbi()`、`derive_tags()`（中文結果映射標準碼 `HR/3B/2B/1B/BB/HBP/SF/SO/E/FC/OUT/K_PITCH/PITCH/WEB_GEM/FIELD`；正規式 `帶有\s*(\d+)\s*分打點` 萃取 RBI，`HR` 保底 `>= 1`）；
  - `query_clips()`（支援 `player_uid`、`season`、`date_range`、`tournament`、`role`、`tags`、`--events` + `--min-rbi` 交集 / `--or-min-rbi` 聯集、`chronological|reverse|impact` 排序、`--max-clips`、`--max-duration`）；
  - `load_recipe()` / `save_recipe()`（驗證 `ReelRecipe` v1.1 與向下相容 v1.0）。
- **[NEW] `scripts/build_highlights_index.py`**：
  1. 結合 `data/pirates.db`、`data/gemini_manifests/`、`manifest_index.json`、`config/roster_mapping.yaml`、`config/player_reels.yaml` 與儲存後端（`--offline-public-only` 模式則純離線重用進 Git 的 `data/segment_durations_manifest.json`）。
  2. 複用 `src/clips_manifest.py` 的 `align_pa_sequence_with_batters()` 與 `src/export_json.py` 的 `resolve_pirate_side()`，產出不可變 `clip_id` 與 4 種切片型態定位 `SegmentRef`。
  3. 本機模式下對尚未紀錄之 `mp4_segments` 執行 `ffprobe` 寫入 `data/segment_durations_manifest.json`（僅存 basename 與數值，鍵名排序），若存在 `uploaded/<folder>.mp4` 則比對 `abs(sum(segments) - uploaded_duration) > 2.0s` 發出 `DURATION_DRIFT_WARN` 並標記 `timing_confidence: "estimated"`。
  4. 同步輸出四份成果並執行內建閘道：
     - `web/public/data/highlights_index.json`（正規化 `games{}` + `players{}`，附 `timing_confidence` 與 `video_source`；超過 500 KB 或隱私掃描失敗直接 Exit 1）；
     - `data/segment_durations_manifest.json`（本機模式增量更新）；
     - `data/private_clip_catalog.json`（私有切片定位總表，`.gitignore`）；
     - `outputs/reels/unmatched_names.csv`（`utf-8-sig`）＋ 與既有 `web/public/data/player-clips.json` 之覆蓋率交叉檢核報告。

---

#### M2：跨場個人精華產生器核心（`tools/player_reel/*` ＋ `scripts/build_player_reel.py`）

- **[NEW] `tools/player_reel/storage.py`**（ADR-04 Right-Sizing）：
  - 保留 `ClipStorageBackend` 抽象介面，Phase 1 實作 **`LocalMountBackend`**（整檔複製至本地快取避開 `G:\` FUSE 隨機 I/O 卡頓）與 **`RcloneBackend`**（`rclone copyto`，`timeout=180s`）；`GDriveAPIBackend` 預留至 Phase 3。
  - 4 種切片型態抽取至 `.cache/player_reel/raw/<clip_id>.mp4`（共用分段暫存於 `.cache/player_reel/segments/`）：
    - `single_file`：直接原子快取；
    - `split_subparts`：下載全部子段後無損拼接（失敗回退重編）；
    - `multi_pa_slice` / `whole_game_slice`：**強制 frame-accurate 轉碼裁切**（`-ss` 精準定位 + `-avoid_negative_ts make_zero`，絕不使用 `-c copy` 粗裁，解決 H-1）。
  - 所有寫入先落 `.<name>.tmp.<pid>` 通過 `ffprobe` 基本檢核後 `os.replace()` 原子替換；`ThreadPoolExecutor(max_workers=4)` 平行抓取、指數退避重試 3 次；單片毀損記錄於 `skipped_clips` 不中斷產出。
- **[NEW] `tools/player_reel/probe.py`**（解決 H-1）：
  - 嚴格 FFprobe 指紋（`timeout=30s`, `stdin=DEVNULL`）：擷取 `vcodec`, `profile`, `codec_tag_string`, `width`, `height`, `sar`, `pix_fmt`, HDR（`arib-std-b67`/`smpte2084`/10-bit/`bt2020`）, VFR（`avg_frame_rate` vs `r_frame_rate` 偏差 `> 2%`）, `video_time_base`（`tbn`）, `start_time`, `video_duration_s`, `has_audio`, `acodec`, `sample_rate`, `channels`, `audio_duration_s`；
  - 強化 `is_fast_concat_compatible()`：必檢上述欄位全一致且 `codec_tag_string == "avc1"`、`|video_duration_s - audio_duration_s| <= 0.05s`、`abs(start_time) <= 0.05s`；
  - `has_faststart()`：解析 MP4 atom 順序驗證 `moov` 位於 `mdat` 之前。
- **[NEW] `tools/player_reel/transcoder.py`**（ADR-02 + 解決 H-1）：
  - Phase 1 穩定預設 `libx264 -preset fast -crf 20`（`showcase` 預設 `1080p30`，支援 `--fps 60`），`timeout=300s`、`stdin=DEVNULL`；
  - **防 A/V 累積漂移**：統一 `-video_track_timescale 30000`、音訊濾鏡強制加 `aresample=async=1:first_pts=0,apad` 並以 `-t <exact_video_dur>` 截齊視音等長；
  - **HDR → SDR**：以已實測可用之 `zscale=t=linear:npl=100,format=gbrpf32le,tonemap=hable:desat=0,zscale=p=bt709:t=bt709:m=bt709:r=tv,format=yuv420p` 處理（異常退回 `format=yuv420p`）；
  - **16:9 與 9:16 構圖**：9:16 採「模糊背景填充 ＋ 中央完整 16:9 主畫面 ＋ 上下方安全區疊字」，不硬裁切揮棒與外野軌跡；
  - **2-pass `loudnorm` 與純靜音防護**：無音軌切片以 `anullsrc=channel_layout=stereo:sample_rate=48000` 補等長靜音軌並跳過 `loudnorm`；有音軌且啟用 `--loudnorm` 時執行 2-pass `loudnorm`（若 Pass 1 量測 `input_i < -60 LUFS` 視為純靜音段跳過增益放大，防底噪爆音）；
  - **BGM 混音**：採 `amix=inputs=2:duration=first:dropout_transition=2:normalize=0` ＋ `volume=0.15` ＋ `alimiter` ＋ 結尾 2.0s `afade=t=out`，視訊流 `-c:v copy` 且強制補 `-movflags +faststart`；
  - **快取鍵**：`(clip_id, src_size_mtime, spec_hash, overlay_hash, template_version)` 原子快取至 `.cache/player_reel/normalized/`。
- **[NEW] `tools/player_reel/graphics.py`**：
  - Pillow 預渲染 RGBA PNG（跨平台 CJK 粗體字體 fallback），支援 `scope: "player"`（個人片頭卡）與 `scope: "mixed"`（團隊／精選合輯片頭卡）雙版型、每段左下角 16:9 / 上下 9:16 Lower-Third（`0.3s ~ duration - 0.3s`）與片尾統計卡（3.0s）。
- **[NEW] `tools/player_reel/chapters.py`**（P0 與 P3 共用，解決 H-4）：
  - 依實測 `ffprobe` 秒數累加 `start_s`；首行非 `00:00` 自動補 `00:00 開場`；
  - **`>= 3600s` 時間格式化**：當總片長達 1 小時以上時，全段統一輸出 `H:MM:SS`（避免 YouTube 混合格式解析失敗）；
  - **`<` `>` 清洗**：強制將 `<` `>` 替換為全形 `＜` `＞` 或移除（防 YouTube API HTTP 400）；
  - **`< 10` 秒合併演算法**：相鄰短段以 ` / ` 合併，末章距總片長 `< 10s` 併入倒數第二章；總章節 `< 3` 標記 `valid_for_youtube=False` 並寫 warning；總字數嚴控 `<= 4,900` 字元；
  - **既有手動時間戳偵測與非破壞性替換**：`has_external_manual_timestamps(desc)` 偵測標記區塊外是否已存在 `0:00`/`00:00`；`upsert_chapter_block()` 僅替換 `--- 打席章節 (Auto-Generated) ---` ... `--- END CHAPTERS ---` 區塊。
- **[NEW] `tools/player_reel/assembler.py` & `scripts/build_player_reel.py`**：
  - 雙軌拼接（Fast 強化指紋直拼／部分標準化 vs Showcase 單段快取後 `-c copy` 秒速合併）、最終 `ffprobe` 驗收（視音軌完整、總長誤差 `< 0.5s`、`+faststart`）、原子輸出 `.mp4` / `.chapters.txt` / `.report.json`；
  - 完整 CLI 參數（支援 `--recipe`、`--player`、篩選/排序/截斷、`--mode`、`--aspect`、`--fps`、`--loudnorm/--no-loudnorm`、`--display-name`、`--bgm`、`--storage`、`--dry-run`、`--save-recipe`、`--keep-temp`）；
  - **明確退出碼契約**：`0` 全部成功、`2` 部分跳過比例 `> 20%` 警示、`1` 致命錯誤。

---

### Phase 2（前端聯動、YouTube 章節自動化與 CI 整合）：`M3 + M4`

#### M3：戰情儀表板雙向串接、跨場連播抽屜與「網頁挑片車」（`web/`）

嚴格遵守 `AGENTS.md`（Vanilla TypeScript 零框架、MWG 優先、Baseline Widely available ＋ 漸進增強、亮暗色 `tokens.css`、無障礙鍵盤與 IME 安全）：

- **[NEW] `web/src/types/highlights.ts`**：定義 `HighlightsIndexDataset`、`HighlightGameMeta`、`HighlightClipEntry`、`PlayerReelEntry`、`ReelCartItem`、`ReelRecipeV11`（含 `scope: "player" | "mixed"`、`player_uid: string | null`）與 `PlayerFsmState`。
- **[NEW] `web/src/core/highlights-store.ts`**（解決 H-3）：
  - 單例非同步載入 `./data/highlights_index.json`（含錯誤邊界優雅降級：404 / 格式異常靜默隱藏影音 UI，原有五大分頁 100% 正常）；
  - **版本化 `localStorage` 挑片車持久化**（key: `pirates-reel-cart-v1`）：載入索引後自動過濾已失效的 `clip_id` 並更新徽章；
  - 支援單球／批次加入、移除、清空、上下排序（`moveItem`），依車內球員自動推導 `scope: "player" | "mixed"`；
  - 匯出純 ASCII 檔名 `reel_recipe_YYYYMMDD_HHMMSS.json` 與安全跨 Shell CLI 指令（`python scripts/build_player_reel.py --recipe "./reel_recipe_YYYYMMDD_HHMMSS.json"`）。
- **[NEW] `web/src/components/youtube-player.ts`**（ADR-03 + 解決 H-2）：
  - 實作第五節 5.2 之 **FSM 狀態機**；
  - 必設 `playerVars: { playsinline: 1, rel: 0, origin: location.origin }`；
  - 同 `yt_id` 切換改用 `player.seekTo(t, true)` 消除閃爍與重緩衝，跨 `yt_id` 才呼叫 `loadVideoById({ videoId, startSeconds })`；
  - 以 **250ms JS 時間守衛**判定 `currentTime >= clipEnd - 0.1s` 觸發自動跳下一球（`endSeconds` 僅設 `Math.ceil(t + d + 1)` 作備援）；
  - 跳轉後 1.8s 仍停於 `CUED`/`UNSTARTED` 進入 `AUTOPLAY_BLOCKED`，顯示非侵入式「點擊播放器繼續下一球」按鈕；
  - `onError`（100/101/150）標記該球不可播並自動跳轉，連續錯誤達 **3 次** 啟動斷路器 `CIRCUIT_OPEN` 停止自動跳轉並提供原 YouTube 外開連結。
- **[NEW] `web/src/components/highlight-drawer.ts` & `web/src/components/reel-cart.ts`**（遵循 MWG `dialog`、`tabs`、`copy-button`）：
  - 原生 `<dialog closedby="any" aria-labelledby="...">` ＋ `showModal()`（不加 `role="dialog"`、`aria-modal` 或 `body { overflow: hidden }`；套用 `dialog:modal { overscroll-behavior: contain; }` 與 `dialog::backdrop { overflow: hidden; overscroll-behavior: contain; }`；`display` 限定於 `dialog[open]`）；
  - Safari `closedby="any"` fallback 必檢查 `if (!('closedBy' in HTMLDialogElement.prototype))`（大寫 `B`），且要求 `pointerdown` / `pointerup` 皆於 `getBoundingClientRect()` 外部且 `event.target === dialog`；
  - **監聽原生 `close` 事件** 統一暫停播放器並清除 250ms timer（涵蓋 `Esc`、遮罩點擊與關閉鈕）；
  - 抽屜內建無障礙雙頁籤（`role="tablist"` 補齊 `ArrowLeft/Right/Home/End` 與 roving `tabindex`）：「播放佇列」＋「🛒 精華挑片車」；
  - 複製 CLI 指令按鈕依 MWG `copy-button` 實作 `command="--copy" commandfor="..."` ＋ `if (!('CommandEvent' in window))` click fallback、`navigator.clipboard.writeText()`（附同步 `legacyCopy` 最後防線）、按鈕外部 `role="status"` live region（`opacity` 顯示、不禁用按鈕、重複訊息附 `\u00A0` 支援 VoiceOver）。
- **[MODIFY] `web/src/main.ts`、`header.ts`、`opponents.ts`、`player-clips.ts`、`player-profile.ts`、`components.css`**：
  - `opponents.ts`：場次列掛載「▶ 精華 (N)」開啟抽屜；
  - `player-clips.ts`：單場彙總列掛載「▶ N」徽章，頂部新增「▶ 跨場連播全部精華」與「＋ 全部加入挑片車」；
  - `player-profile.ts`：頂部掛載「🏆 年度個人精華」卡片（`reels[]` 非空時），下方新增「🎬 跨場影音精華 & 挑片」區（支援球季、盃賽 IME 安全搜尋、長打／打點過濾、連播與加入挑片車）；
  - `header.ts`：顯示「🛒 挑片車 (N)」捷徑按鈕（僅 `highlights_index` 可用時顯示）；
  - `components.css`：全數採用 `tokens.css` 亮暗色變數並支援 `prefers-reduced-motion`。

---

#### M4：YouTube 逐打席章節自動化與配額安全回填（解決 H-4）

- **[NEW] `scripts/sync_yt_chapters.py`**：
  - 支援 `--mode single --game-id <match_id|yt_id>` 與 `--mode backfill --daily-limit 20 --dry-run`（選配 `--overwrite-manual-timestamps`）；
  - **50 筆批次讀取（Batch Read）**：以 `youtube.videos().list(part="snippet,contentDetails", id="id1,id2,...,id50")` 每次查詢最多 50 支（92 支僅花 2 units），取得完整 `title/categoryId/tags/defaultLanguage/description` 與 `contentDetails.duration`；
  - **安全寫入前校驗**：① 以實際 `contentDetails.duration` 校驗 `last_chapter + 10s <= video_duration`；② `has_external_manual_timestamps()` 命中既有手動時間戳時預設安全跳過並記錄 warning；③ 若遠端說明欄已等於目標內容，免呼叫 `update` 並補寫本地 state hash；
  - **嚴格重試與配額熔斷**：僅對 `429`/`5xx` 指數退避重試，`400/403/404` 絕不重試；遇 `quotaExceeded` 立即原子存檔 `data/yt_chapter_backfill_state.json`（強制 `sort_keys=True, indent=2`）並安全中止；
  - 複用 `src/highlights_sync.py` 之雙 Token 品牌帳戶驗證（`build_drive_and_youtube_services(need_drive=False, need_youtube=True)`）。
- **[MODIFY] `src/highlights_sync.py`**：
  - 新增 `--no-chapters`（預設啟用）；新賽精華上傳前若可產出合法章節（`valid_for_youtube == True`），直接將清洗後章節標記區塊附於首次 `videos.insert` 之 `description`（**0 額外 `videos.update` 配額**），上傳成功後同步更新 `data/yt_chapter_backfill_state.json`。
- **[MODIFY] `.github/workflows/sync-highlights.yml`**：
  - 於靜態匯出階段加入 `python -u scripts/build_highlights_index.py --offline-public-only`（重用進 Git 的 `data/segment_durations_manifest.json` 確保與本機 100% 一致）與 `python -u scripts/check_privacy_hygiene.py`（隱私與體積紅線阻斷閘道）；
  - 將 `web/public/data/highlights_index.json` 與 `data/yt_chapter_backfill_state.json` 納入異動偵測與提交清單。

---

### Phase 2.5（v3.2）：獨立第 6 分頁「跨場影音精華 & 挑片」與投球／守備全收錄

#### 實測盤點數據（2026-12-24 離線驗證）
- **Manifest 覆蓋率**：`87/87` 份 `data/gemini_manifests/*.json` 均同時涵蓋上下半局，無需重剪影片。
- **對手打席對齊與投手歸戶**：96 場精華賽程共 **2,260** 個對手進攻打席，離線對齊率 **99.6%（2,250 筆）**；透過 `match_lineups`＋`match_events (pitch_change)` 可 **100% 歸戶當下投手 `player_uid`（0 筆缺漏）**，分布如下：
  - `OUT_PITCH`：708 筆｜`HIT_PITCH`：555 筆｜`K_PITCH`：438 筆｜`BB_PITCH`：339 筆｜`ERR_PITCH`：156 筆｜`HBP_PITCH`：54 筆
- **守備參與歸戶**：共可歸戶 **1,093 筆**守備參與紀錄（刺殺／封殺／助殺 686、飛球接殺 255、守備失誤 144、雙殺 5、妨礙 3），其中 **298 筆**屬同打席多名海盜野手參與情境（如游擊傳一壘刺殺）。
- **體積預估**：既有打擊 2,169 筆（346.3 KB raw / 43.7 KB gzip）＋ 投球 2,250 筆 ＋ 守備 ~1,100 筆 ≈ **5,520 筆**；未瘦身預估 ~850–950 KB raw（~100–120 KB gzip），經零損失欄位瘦身後預估壓至 **~650–800 KB raw（~80–100 KB gzip）**。

#### 已確認收錄粒度與邊界
- **投球（`role="pitching"`）**：**全部投球打席皆收錄**，事件碼細分為 `K_PITCH`（三振／不死三振）、`BB_PITCH`（保送）、`HBP_PITCH`（觸身）、`OUT_PITCH`（全出局打席）、`HIT_PITCH`（被安打／被全壘打）、`ERR_PITCH`（失誤上壘／妨礙）、`PITCH`（其他保底）。
- **守備（`role="defense"`）**：**所有參與守備皆收錄**（所有參與出局的守備、美技、雙殺、阻殺、刺殺、飛球接殺、失誤），事件碼細分為 `WEB_GEM`（美技／雙殺／阻殺／助殺）、`PUTOUT`（刺殺／封殺／觸殺）、`CATCH`（飛球接殺）、`ERR_FIELD`（守備失誤）、`FIELD`（其他參與守備）。
- **非打席跑壘事件邊界**：緊接於打席後發生之本壘／壘包觸殺（如 `在本壘遭到捕手觸殺出局`）附掛至前序 PA 切片產出 `defense` 片段；發生於兩打席之間、未切入單場精華 `mp4_segments` 且僅存於原直播 `non_pa_event_anchors` 的獨立牽制／盜壘阻殺，於 `video_source="highlight"` 場次中不強塞估算秒數，避免播放器跳錯畫面。

---

#### M5：後端資料契約、投球／守備全歸戶、欄位瘦身、雙層體積閘道與剪片／章節防呆

- **[MODIFY] `tools/player_reel/models.py`**：
  - 新增純 ASCII 守位代碼對照表 `DEFENSE_POS_CODES`（`投→F1`、`捕→F2`、`一→F3`、`二→F4`、`三→F5`、`游→F6`、`左→F7`、`中→F8`、`右→F9`）。
  - 擴充 `make_clip_id(..., pos_code: Optional[str] = None)`：守備帶守位時輸出 `{match_id}_PA{pa_index:02d}_defense_F{1..9}`（未傳 `pos_code` 時維持 `{match_id}_PA{pa_index:02d}_defense` 向下相容）。
  - `ClipRecord` 新增選填欄位 `position: Optional[str] = None`。
- **[MODIFY] `tools/player_reel/catalog.py`**：
  - 擴充 `IMPACT_WEIGHTS` 與 `normalize_event_type()` 完整支援：
    - 投球：`K_PITCH`（三振，權重 40）、`OUT_PITCH`（全出局打席，權重 22）、`BB_PITCH`（保送，權重 5）、`HBP_PITCH`（觸身，權重 5）、`HIT_PITCH`（被安打，權重 4）、`ERR_PITCH`（失誤上壘，權重 4）、`PITCH`（保底，權重 5）。
    - 守備：`WEB_GEM`（美技／雙殺／阻殺／助殺，權重 50）、`CATCH`（飛球接殺，權重 30）、`PUTOUT`（刺殺／封殺／觸殺，權重 28）、`ERR_FIELD`（失誤，權重 5）、`FIELD`（其他參與守備，權重 15）。
  - 擴充 `derive_tags(event_type, rbi, event_text, role=...)`：投球補上 `strikeout` / `pitch_out` / `walk` / `hbp` / `hit_allowed` / `error`；守備補上 `web_gem` / `double_play` / `caught_stealing` / `putout` / `catch` / `defense_out` / `error`。
- **[MODIFY] `scripts/check_privacy_hygiene.py`**：
  - 將單一 500 KB 硬上限升級為**雙層體積閘道**：
    - **黃燈警示（Warning，不中斷 CI）**：未壓縮 `> 1,024 KB`（1 MB）或 gzip `> 180 KB` → 印出 `::warning::` 提醒可規劃啟動 Phase 3 按球季分片。
    - **紅燈硬上限（Hard Limit，Exit 1）**：`MAX_HIGHLIGHTS_INDEX_BYTES = 2 * 1024 * 1024`（**2,048 KB / 2 MB**）且 gzip 上限 **`300 KB`** → 阻斷異常膨脹或誤塞原始資料。
- **[MODIFY] `scripts/build_highlights_index.py`**：
  - **唯讀資料擴充**：補查 `match_lineups`（`player_uid IS NOT NULL`）並放寬 `match_events` 涵蓋 `pa`、`pitch_change`、`runner`、`sub`（含 `pitcher_uid`、`pitcher_name`、`outs_delta`、`involved_positions`），維持本機與 `--offline-public-only` **100% 位元一致**。
  - **守備半局狀態追蹤器 `_resolve_fielding_half_attributions()`**：嚴格對齊 `src/match_events.py` 歸戶規則——以 `resolve_pirate_side()` 精準判斷海盜攻／守半局（相容海盜內戰）、追蹤先發與 `pitch_change` 換投、排除 `coach_pitch_888`、追蹤 `active_pos_by_uid` 與 `pos_uncertain_uids`（投手退場後守位不確定者不誤歸；投手參與守備需符合 `投手接到/接殺/接球/傳/失誤/方向/前` 關鍵字以避免三振誤記守備），並將緊接 PA 且 `outs_delta > 0`、`involved_positions` 非空的本壘／壘包觸殺附掛至前序 PA 切片。
  - **共用切片定位**：抽出 `_resolve_clip_timing_and_segment()`，供 `batting`、`pitching`、`defense` 共用完全一致的四型態切片定位與 `(t, d)` 計算。
  - **公開索引零損失欄位瘦身**：當 `desc` 與事件碼中文完全等價時省略 `desc`（交由前端 `getClipEventLabel()` 呈現），並僅保留無法由 `ev` 直接推導之加值 `tags`（如 `clutch`、`double_play`、`caught_stealing`），同時為守備片段附帶輕量欄位 `pos`（如 `"游"`）；使 ~5,520 筆總量壓縮至約 **650–800 KB raw（~80–100 KB gzip）**。
  - **指標擴充**：摘要新增 `clips_batting`、`clips_pitching`、`clips_defense`。
- **[MODIFY] `scripts/sync_yt_chapters.py`**：
  - **防單場 YouTube 章節重複**：`collect_highlight_video_segments()` 改以 `(int(round(t_val)), pa_key)` 去重並依優先序 `batting > pitching > defense` 僅保留 **1 筆代表章節**，防止同球出現投手＋多名野手（或海盜內戰）造成單場 YouTube 說明欄重複秒數或突破 5,000 字上限。
- **[MODIFY] `tools/player_reel/assembler.py`、`tools/player_reel/graphics.py`、`scripts/build_player_reel.py`**：
  - `_build_stats_summary()` 擴充投球（奪三振、解決打席）與守備（美技／雙殺、守備出局）統計摘要；
  - `render_lower_third()` 依角色顯示語意標籤與守位（如投球 `⚾ 奪三振`、守備 `🧤 [游] 雙殺`）；
  - `build_player_reel.py` CLI `--role` 預設值由 `batting` 調整為 **`all`**（支援 `batting|pitching|defense|all`；`--recipe` 匯入不受 `--role` 限制）。

---

#### M6：前端獨立第 6 分頁「跨場影音精華 & 挑片」、雙層篩選與抽屜／挑片車升級

- **[MODIFY] `web/src/components/tabs.ts`**：
  - `MAIN_TABS` 擴充並重排為 6 個主分頁，顯示順序如下：
    1. `opponents`：`⚔️ 賽程戰果與對手分析`
    2. `clips`：`🎬 球員影片集合`
    3. **`reel`：`🎞️ 跨場影音精華 & 挑片`** ← 新增獨立第 6 分頁
    4. `player`：`👤 球員跨屆成長檔案`
    5. `leaderboards`：`🏆 投打排行榜`
    6. `overview`：`📊 分隊戰情總覽`
  - 嚴格遵循 MWG `tabs` 指南：單列橫向捲動容器（絕不折行）、`role="tablist"`／`role="tab"`／`role="tabpanel"`、不加 `aria-controls`、以 `aria-selected` 搭配 `border-block-end` 偽元素指示線、支援 `ArrowLeft`/`ArrowRight`/`Home`/`End` 與 `scrollIntoView({ block: "nearest", inline: "nearest" })`。
- **[MODIFY] `web/src/types/data.ts` & `web/src/core/store.ts`**：
  - `TabId` 與 `VALID_TABS` 新增 `"reel"`（位於 `"clips"` 之後、`"player"` 之前）。
  - `serializeStateToSearch()` 於 `state.tab === "reel"` 時序列化 `uid=<selectedPlayerUid>`，支援 `?tab=reel&uid=蔡〇宇_2015-11` 分享連結直達。
- **[MODIFY] `web/src/types/highlights.ts` & `web/src/core/highlights-store.ts`**：
  - `HighlightClipEntry` 與 `ResolvedHighlightClip` 新增選填欄位 `pos?: string`。
  - 新增 `HighlightRoleFilter = "all" | HighlightClipRole` 與完整投打守 `PlayerHighlightFilterPreset`（打擊：`hits` / `xbh` / `rbi` / `bat_bb` / `bat_so`；投球：`pitch_k` / `pitch_bb_hbp` / `pitch_out` / `pitch_hit` / `pitch_err`；守備：`def_gem` / `def_putout` / `def_catch` / `def_out` / `def_err`）。
  - 新增共用輔助函式：`getClipRoleLabel(role)`、`getClipEventLabel(clip)`、`getPlayerRoleCounts(uid, season?)`、`getPlayersWithHighlights()`。
  - **單場連播去重防呆**：`getGameClips(matchId)` 改依 `(pa || clip_id)` 去重（優先序 `batting > pitching > defense`），避免在「賽程戰果與對手分析」點擊單場 `▶ N` 時同一球重複播放 2–3 次；個人視角 `getPlayerClips(uid)` 則完整保留該球員的打／投／守所有片段。
- **[NEW] `web/src/views/player-reel.ts`**：
  - 獨立第 6 分頁視圖 `createPlayerReelView(options)`：
    1. **頂部搜尋與動作列**：複用 `createPlayerCombobox`（有精華片段球員優先置前、IME 安全、`player_uid` 精準歸戶）＋ `▶ 連播篩選結果 (N)`、`＋ 全部加入挑片車`、`🛒 開啟挑片車 (M)`、`🔗 複製分享連結`（帶 `role="status"` 回饋）。
    2. **載入中／不可用／無精華防呆狀態**：無片段時列出片段數最多的前 8 位球員快速體驗按鈕。
    3. **球員摘要橫幅與 4 張 KPI 卡**：總片段數、打擊精華數、投球精華數、守備精華數。
    4. **年度個人精華成片區**：`players[uid].reels[]` 非空時於上方呈現成片卡片。
    5. **雙層無障礙篩選列**：
       - 第一層角色群組（`role="group"`＋`aria-pressed`）：`全部 (N)` / `🏏 打擊 (B)` / `⚾ 投球 (P)` / `🧤 守備 (D)`，切換角色時重置第二層子篩選為「全部」。
       - 第二層事件子篩選群組（隨角色動態顯示）：
         - `all`：`全部` / `打擊安打` / `打擊長打` / `投球三振` / `投球出局` / `守備出局・美技` / `失誤`
         - `batting`：`全部打擊` / `安打` / `長打` / `打點` / `保送・觸身` / `三振`
         - `pitching`：`全部投球` / `三振 (K)` / `保送・觸身` / `全出局打席` / `被安打` / `失誤上壘`
         - `defense`：`全部守備` / `美技・雙殺・阻殺` / `刺殺・封殺・觸殺` / `飛球接殺` / `失誤`
       - 搭配球季下拉選單與處理 `isComposing` 之中文關鍵字搜尋輸入框（`haystack` 涵蓋角色中文名、守位 `pos`、事件中文名與 `desc`）。
    6. **片段清單**：顯示角色色標徽章、中文事件與守位標籤、局數、秒數、日期、對手、盃賽、簡述、單球播放與挑片車切換鈕。
- **[MODIFY] `web/src/views/player-profile.ts` & `web/src/main.ts`**：
  - 將原本內嵌於 `player-profile.ts` 底部的 `hlSection` 與 `reelsSection` 完整搬移至獨立第 6 分頁，避免重複渲染與維護；於 `player-profile.ts` 頂部工具列新增 `🎞️ 跨場影音精華` 快捷按鈕（緊鄰 `🎬 查看影片集合`）一鍵跳轉 `?tab=reel&uid=<player_uid>`。
  - `main.ts` 引入並掛載 `playerReelView` 至 `"reel"` 分頁，在 `renderState()` 補上 `case "reel"`，並將 `curTab === "reel"` 納入 `highlightsStore.subscribe()` 重繪條件。
- **[MODIFY] `web/src/components/highlight-drawer.ts`、`web/src/components/reel-cart.ts`、`web/src/styles/components.css`**：
  - 佇列清單與挑片車清單項目加上角色徽章（`打擊`／`投球`／`守備`）並使用 `getClipEventLabel(clip)` 顯示中文事件標籤（如 `投球・三振`、`守備・[游] 刺殺`）。
  - 更新 `reel-cart.ts` 空車提示文案（新增「跨場影音精華 & 挑片」分頁）與 Lower-Third 核取方塊文案為「片段資訊字幕 (Lower-Third)」。
  - `components.css` 新增角色語意徽章 `.reel-role-badge`（`--batting`／`--pitching`／`--defense`，沿用 `tokens.css` 亮暗色變數確保 WCAG 對比）與雙層篩選列 `.reel-filter-stack` 響應式樣式。

---

### Phase 3（按需觸發之規模化擴展，非 Phase 5 首波必做）
- 單次本機編碼耗時 `> 5 分鐘` → `transcoder.py` 新增 `--hwaccel auto`（限 `nvenc`/`videotoolbox` 實測探測＋自動回退 `libx264`）。
- 需於無 `rclone` 之雲端容器執行剪片 → `storage.py` 補上 `GDriveAPIBackend`。
- 場次突破 `200+` 場觸發 `1,024 KB` 黃燈警示時 → 升級為輕量總表 `highlights_meta.json` ＋ 按球季分片（`highlights_<season>.json`）lazy-load。
- 快取容量管理：`scripts/build_player_reel.py --prune-cache --max-cache-gb 5`。

---

## 七、可觀測性與完整驗證計畫（Verification Plan）

### 7.1 結構化指標與告警門檻
- **索引管線**：輸出 `games_total`、`games_highlight_exact`、`games_raw_fallback`、`clips_matched`、`clips_batting`、`clips_pitching`、`clips_defense`、`clips_unmatched`、`public_json_kb`、`public_json_gzip_kb`、`duration_drift_warnings`（v3.2 雙層體積閘道：`public_json_kb > 1024` 或 `gzip > 180` → `::warning::` 黃燈；`public_json_kb > 2048` 或 `gzip > 300` 或隱私掃描失敗 → **Exit 1** 紅燈；未匹配或時長漂移 → `::warning::`）。
- **剪輯引擎**：輸出 `requested_clips`、`included_clips`、`skipped_clips`、`cache_hit_rate`、`total_encode_s`、`output_duration_s`、`duration_error_s`（跳過率 `> 20%` → **Exit 2**）。
- **YT 同步**：輸出 `videos_checked`、`videos_updated`、`videos_skipped_idempotent`、`videos_skipped_invalid_chapters`、`estimated_quota_units_used`。

### 7.2 Python 離線自動化測試（`tests/`）

1. **`tests/test_roster_and_catalog.py`**（M0 + M1）：
   - 同名選手強制消歧（`蔡〇宇_2015-11` vs `蔡〇宇_2017-06`）、`coach_pitch_888` 排除、事件映射、RBI 解析、`--events` + `--or-min-rbi` 聯集與 `--min-rbi` 交集、`impact` 排序、`--max-duration` 截斷、`ReelRecipe` v1.0/v1.1 往復驗證；
   - **[增補]** `test_clip_id_determinism_across_rebuilds`（亂序／新增場次後既有 `clip_id` 100% 不變）；
   - **[增補]** `test_offline_ci_matches_local_index_bit_for_bit`（`--offline-public-only` 重用 `segment_durations_manifest.json` 產出與本地位元一致）；
   - **[增補]** `test_privacy_hygiene_blocks_local_real_names`（注入模擬 `roster_mapping.local.yaml` 真名驗證公開產物零洩漏與 `check_privacy_hygiene.py` 攔截）；
   - **[v3.2 增補]** 無碰撞守位 `clip_id`（`make_clip_id(..., pos_code=...)` 驗證同 PA 多野手與海盜內戰不撞鍵）、投球／守備事件分類（`K_PITCH` / `BB_PITCH` / `HBP_PITCH` / `OUT_PITCH` / `HIT_PITCH` / `ERR_PITCH` 與 `WEB_GEM` / `PUTOUT` / `CATCH` / `ERR_FIELD`）、含對手進攻半局與換投／多野手夾具之本機與 `--offline-public-only` 位元一致及 `coach_pitch_888` 排除；
   - **[v3.2 增補]** 雙層體積閘道驗證（`1,024 KB` raw / `180 KB` gzip 黃燈警示不中斷、`2,048 KB` raw / `300 KB` gzip 紅燈 Exit 1）。
2. **`tests/test_player_reel_e2e.py`**（M2）：
   - 7 種 FFmpeg 動態合成夾具（1080p60 正常、720p30 44.1k mono 舊檔、無音軌靜音、6 秒短片、毀損假檔、`PA03a`+`PA03b` Split-Subpart、`PA01-PA03` Multi-PA），斷言 `fast` / `showcase (16:9 & 9:16)` / `--recipe` / `--dry-run`、視音雙軌、目標規格、`+faststart`、誤差 `< 0.5s`、`.chapters.txt` 合規與 `skipped_clips`；
   - **[增補]** `test_concat_20_clips_av_sync_drift`（音視相差 60ms 夾具連拼 15–20 段，斷言最終成品 `|dur_v - dur_a| < 0.1s`）；
   - **[增補]** `test_multi_pa_frame_accurate_cut`（多段純色畫面驗證裁切第 2 打席首幀即目標色，非前 GOP 色）；
   - **[增補]** `test_silent_audio_track_skips_loudnorm` 與 `test_bgm_preserves_clip_volume_and_faststart`；
   - **[增補]** `test_atomic_cache_survives_corrupt_tmp`。
3. **`tests/test_chapters_validator.py`**（M2 + M4）：
   - `00:00` 首行補齊、相鄰短片合併至 `>= 10s`、末章 `< 10s` 合併、`< 3` 章節警告、4,900 字元上限、非破壞性標記區塊替換；
   - **[增補]** `test_sanitizes_angle_brackets_and_over_one_hour_format`（`<` `>` 清洗 ＋ `>= 3600s` `H:MM:SS`）；
   - **[增補]** `test_detects_existing_manual_timestamps_safely`；
   - **[增補]** `test_batch_videos_list_50_ids_per_call`（Mock 驗證 92 支影片僅耗 2 次 `videos.list` = 2 units、保留 `title/categoryId/tags`、`400/403` 絕不重試、`quotaExceeded` 存檔中止）；
   - **[v3.2 增補]** 多角色同 PA 章節去重（單場同時含 `batting` / `pitching` / `defense` 時，`collect_highlight_video_segments()` 依 `(t, pa_key)` 去重且採 `batting > pitching > defense` 僅留 1 筆代表章節）。

**Python 驗證指令**：
```powershell
.venv\Scripts\pytest.exe tests/test_roster_and_catalog.py tests/test_chapters_validator.py tests/test_player_reel_e2e.py -v
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py
.venv\Scripts\pytest.exe tests/test_clips_manifest.py tests/test_highlights_merge.py tests/test_highlights_sync.py -v
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
```

### 7.3 前端自動化測試與強制閘道（`web/`）

- **[NEW] `web/src/tests/highlights.test.ts`**：
  - `highlights_index.json` 優雅降級（404 / 壞 JSON 零例外）、篩選與 Virtual Playlist 前進／後退；
  - **[增補]** `localStorage` 挑片車持久化與失效 `clip_id` 自動清理；
  - **[增補]** 多球員混選匯出 `scope: "mixed"`、`player_uid: null` 與純 ASCII 配方檔名；
  - **[增補]** YouTube `onError` 連續 3 次啟動斷路器 `CIRCUIT_OPEN` 停止自動跳轉；
  - **[增補]** `<dialog>` 原生 `close` 事件觸發 `player.pauseVideo()` 並清除守衛計時器；
  - **[v3.2 增補]** 投球／守備角色篩選與全部新增子事件篩選（三振、保送觸身、投球出局、被安打、失誤上壘、美技雙殺、刺殺、接殺、守備失誤）、`getGameClips()` 去重防同球重播、`parseStateFromSearch` / `serializeStateToSearch` 支援 `?tab=reel&uid=...`、以及真實 `web/public/data/highlights_index.json` 三角色覆蓋率斷言。

**前端驗證指令（`AGENTS.md` 強制閘道）**：
```powershell
cd web; npm run typecheck; npm test; npm run build
cd ..; npx.cmd modern-web-guidance@latest legacy-scan ./web/src
```

### 7.4 分階段實機手動驗收（DoD Gate）
- **Phase 1 DoD**：本機執行 `build_highlights_index.py --storage auto` 與 `build_highlights_index.py --offline-public-only` 比對公開 JSON 差異為 `0`；確認 `<= 500 KB` 且 `check_privacy_hygiene.py` 全綠；實機產出 1 位球員之 `fast` 與 `showcase (16:9 / 9:16)` 檢視影音同步與遮罩名。
- **Phase 2 DoD**：於桌面瀏覽器與行動模擬實測亮暗色抽屜、鍵盤與 `Esc` 關閉停音、同場 `seekTo` 無閃爍與跨場連播、挑片車匯出 `reel_recipe_*.json` 並以複製指令於 PowerShell 直接跑通 `build_player_reel.py`；移除 `highlights_index.json` 確認原站零報錯；以 `sync_yt_chapters.py --mode single` 實測 1 支測試影片確認 YouTube 進度條章節生效且二次執行為 0 `update` 冪等跳過。
- **Phase 2.5（v3.2）DoD**：
  - 確認 6 個主分頁順序依序為「賽程戰果與對手分析 → 球員影片集合 → **跨場影音精華 & 挑片** → 球員跨屆成長檔案 → 投打排行榜 → 分隊戰情總覽」，手機寬度單列橫向捲動與鍵盤左右鍵切換正常；
  - 在「跨場影音精華 & 挑片」頁選取具投／打／守紀錄球員（如 `蔡〇宇_2015-11`），依序切換三角色與各細項子篩選、開啟抽屜連播、從「球員跨屆成長檔案」點擊 `🎞️ 跨場影音精華` 跳轉 `?tab=reel&uid=...`，並確認混選匯出配方檔與亮暗色角色徽章對比清晰；
  - 重建後公開索引符合雙層體積閘道（瘦身後預期 650–800 KB raw / 80–100 KB gzip），`check_privacy_hygiene.py` 通過，且單場 `▶ N` 連播與 YouTube 章節均無重複秒數。
