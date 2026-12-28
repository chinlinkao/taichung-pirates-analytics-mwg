# 實作計畫：球員頁面／個人精華新增 `baserunning`（跑壘）片段分類

> **實作狀態**：已依三項預設決策完成實作（commit `7c21af4`），並於「跑壘片段實作2」延伸落地三季跑壘合輯增量打包管線（`scripts/build_baserunning_compilations.py` ＋ `config/baserunning_compilations.json`，2024–2026 共 279 球）與 YouTube IFrame Error 101/150 `EMBED_BLOCKED` 友善提示。

## 1. 目標說明與現況數據盤點

本計畫旨在為台中小海盜棒球數據庫的兩大球員影音場域——**Tab 5「球員影片集合（`player-clips`）」**與**Tab 3「精華影音剪輯／個人精華（`player-reel`）」**——完整新增第四種片段分類 **`baserunning`（跑壘）**，收錄盜壘成功、盜壘失敗、牽制出局、提早離壘出局、其他壘間觸殺／封殺出局、暴投／捕逸進壘得分、失誤進壘等獨立跑壘事件。

經實測盤點現有 `data/pirates.db` 與 181 份 `data/gemini_manifests/*.json` 後，整理出三個必須精準處理的架構關鍵：

1. **海盜進攻半局 `event_type = 'runner'` 實測共 2,444 筆**：
   - **獨立跑壘事件（1,548 筆）**：盜壘成功（584）、暴投／捕逸進壘得分（451）、守備／牽制失誤進壘（268）、牽制出局（83）、盜壘失敗（68）、其他壘間觸殺／妨礙出局（54+）、提早離壘出局（17）、其他跑壘事件（23）。
   - **打席連帶回本壘得分（896 筆）**：如 `壘上跑者XXX回本壘得分`，直接發生於前一打席終結球畫面內。
   - **同隊同名防呆**：1,548 筆中共有 **1,510 筆**可單一歸戶，**37 筆**為同隊同名選手（如 `蔡〇宇_2015-11` vs `蔡〇宇_2017-06`），不得只靠遮罩姓名歸戶，必須追蹤**同半局前序打席上壘者 `player_uid`** 精準消歧。
2. **精準時間錨點覆蓋率**：
   - 現有 181 份去敏 Manifest 的 `non_pa_event_anchors` 已精準標記 **279 筆**海盜獨立跑壘事件的原片起訖秒數（`start_sec`～`end_sec`），出局類覆蓋率極高（牽制出局 59/83、提早離壘 13/17、盜壘失敗 42/68、其他觸殺出局 28/54、盜壘成功 73/584、暴投／捕逸 43/451、失誤進壘 18/268、其他 3/23）。
   - 其餘未標記的獨立跑壘事件，Track M 引擎（`src/clips_manifest.py`）已具備**前後打席物理空窗線性內插**（`gemini_manifest_interp`）。
3. **跨影片來源播放（關鍵架構點）**：
   - 單場賽事精華 MP4（`highlight_videos` 與 `mp4_segments/`）**只收錄正式 PA、不含獨立跑壘事件**；獨立跑壘畫面只存在於**原完整比賽影片（`raw_yt_id`）**。
   - 因此在 `highlights_index.json` 中，為單筆切片加上**選填覆寫欄位 `yt?: string`**（僅當該切片需播原片而非該場賽事精華時寫入；既有 10,026 支 PA 切片零位元組開銷），前端 `resolveClipPlayback()` 取 `clip.yt ?? clip.game.yt_id`，即可在網頁內建播放器中讓「賽事精華 PA 片段」與「原片跑壘片段」**無縫跨源連播、單球微調、加入剪輯車與分享連播網址**。

---

## 2. 待確認的 3 項設計決策

> **說明**：若無異議，將直接採用各項目括號內標註的預設方案。

1. **是否納入「打席連帶回本壘得分（896 筆）」？**
   - **（預設：否）** 僅收錄 1,548 筆獨立跑壘事件，避免與打擊片段高度重複。
   - *若選「是」*：連帶得分可歸為 `BR_SCORE` 並直接沿用該 PA 的精華切片時間軸（優點是可直接從現有 `mp4_segments/` 無損剪成個人精華 MP4）。
2. **Tab 3「精華影音剪輯」的 `baserunning` 收錄門檻？**
   - **（預設：僅收錄有 `non_pa_event_anchors` 精準起訖秒數的 279 筆）**，確保內建連播精準起訖不播到空白畫面；未來 Gemini Clipper 補標更多盜壘錨點後重跑索引即自動納入。而 **Tab 5「球員影片集合」**則連同前後打席空窗內插（合計 ~1,500 筆）全數列出供查片。
3. **離線／雲端 MP4 成片合成（`scripts/build_player_reel.py`）對 `baserunning` 的處理？**
   - **（預設：第一階段支援 `--raw-videos-dir` 讀取本機／Drive 完整比賽原片進行 `frame_accurate_cut`；若環境未掛載原片目錄，則優雅計入 `skipped_clips` 並印出指引，不中斷其餘 PA 切片成片）**。不預設自動呼叫 `yt-dlp --download-sections`，以免 CI 或無 cookie 環境遇 YouTube 403。

---

## 3. 系統資料流架構

```mermaid
flowchart LR
    subgraph Sources["既有資料源（唯讀）"]
        PBP["myscore.games show_text.php\nmatch_events (event_type='runner')"]
        MF["data/gemini_manifests/*.json\nnon_pa_event_anchors (start_sec/end_sec)"]
    end

    subgraph Backend["後端歸戶與對齊管線"]
        ME["src/match_events.py\n辨識獨立跑壘 + 同半局上壘追蹤消歧\n產出 baserunning_plays"]
        DB["src/db.py\nplayer_video_clips CHECK 遷移\n加入 'baserunning'"]
        TM["src/clips_manifest.py & clips_pipeline.py\nTrack M 錨點鎖定 + 空窗內插\n寫入 player_video_clips"]
        EX1["src/export_clips_json.py\nweb/public/data/player-clips.json\n(+ baserunning_clips / total_baserunning)"]
        EX2["scripts/build_highlights_index.py\nhighlights_index.json (+ yt 覆寫)\nhighlights_meta.json + 球季分片\nprivate_clip_catalog.json"]
    end

    subgraph Frontend["前端介面 (Vanilla TS + MWG)"]
        T5["Tab 5: views/player-clips.ts\n新增「僅跑壘」篩選、跑壘欄、5格KPI、CSV"]
        STORE["core/highlights-store.ts\nresolveClipPlayback(clip.yt ?? game.yt_id)\n跑壘事件標籤與子篩選"]
        T3["Tab 3: views/player-reel.ts\n5格KPI、🏃跑壘角色與子篩選\n跨源連播／剪輯車／分享網址"]
    end

    subgraph Reel["個人精華 MP4 工具鏈"]
        PR["tools/player_reel/\nmodels / catalog / graphics /\nassembler / storage (--raw-videos-dir)"]
    end

    PBP --> ME --> TM --> DB --> EX1 --> T5
    MF --> TM
    PBP --> EX2
    MF --> EX2 --> STORE --> T3
    EX2 --> PR
```

---

## 4. 分模組修改清單

### 模組 A：SQLite Schema 遷移與官網跑壘事件歸戶

1. **`[MODIFY]` `src/db.py`**
   - 將 `SCHEMA_SQL` 中 `player_video_clips` 的 `CHECK` 約束擴充為：
     ```sql
     clip_type TEXT NOT NULL CHECK (clip_type IN ('batting', 'pitching', 'fielding', 'baserunning')),
     ```
   - 新增冪等遷移函式 `ensure_player_video_clips_schema(conn: sqlite3.Connection) -> bool` 並在 `init_db()` 呼叫：
     - 偵測既有 `sqlite_master` 建表語句若未含 `'baserunning'`，於單一交易內原子重建表（`CREATE TABLE player_video_clips__mig ...` → `INSERT INTO ... SELECT ...` → `DROP TABLE player_video_clips` → `ALTER TABLE ... RENAME TO player_video_clips` → 重建 `idx_player_video_clips_uid` 與 `idx_player_video_clips_match`），確保既有 7,575 筆資料零遺失且不破壞外鍵。

2. **`[MODIFY]` `src/match_events.py`**
   - 新增獨立跑壘事件判定與標籤函式：
     - `STANDALONE_BASERUNNING_KEYWORDS`：`("盜壘", "盜二壘", "盜三壘", "盜本壘", "暴投", "捕逸", "牽制", "夾殺", "提早離壘", "觸殺", "失敗", "出局", "妨礙", "失誤", "投手犯規", "野手選擇")`。
     - `is_standalone_baserunning_event(text: str) -> bool`：僅對 `event_type == "runner"` 且命中上述關鍵字者回傳 `True`（排除單純打席連帶的 `壘上跑者XXX回本壘得分`）。
     - `summarize_baserunning_result(text: str) -> str`：回傳精簡中文標籤（如 `盜二壘`、`盜三壘`、`盜本壘`、`盜壘失敗`、`牽制出局`、`提早離壘`、`本壘觸殺`、`壘間出局`、`暴投得分`、`暴投進壘`、`捕逸得分`、`捕逸進壘`、`失誤得分`、`失誤進壘`、`跑壘事件`）。
   - 在 `extract_all_players_involvement()` 中擴充：
     - `ensure_player()` 新增 `"baserunning_plays": []`。
     - 進攻半局（`half_side == batting_half`）逐事件維護 `recent_onbase_uid_by_name: dict[str, str]`（每當打者 `uid` 完成打席或出現 `代跑` 事件時更新 `masked_name -> uid` 映射）。
     - 遇到 `ev["is_runner_event"]` 且 `is_standalone_baserunning_event(ev["text"])` 時解析 `runner_name`：
       - **同隊同名消歧優先順序**：① `recent_onbase_uid_by_name.get(rname)` → ② `by_name[rname][0]`（僅當該姓名於該隊名冊唯一）→ ③ `global_unique_by_name.get(rname)`。嚴禁對無法消歧之同隊同名選手盲目歸戶，並嚴格排除 `COACH_PITCH_UID`（`coach_pitch_888`）。
     - 寫入 `pe["baserunning_plays"]`（含 `half_label`、`inning`、`half_side`、`event_index`、`result_short`、`event_text`）。

---

### 模組 B：Track M 時間軸對齊與 Tab 5 JSON 匯出

3. **`[MODIFY]` `src/clips_manifest.py`**
   - 新增常數 `MANIFEST_BASERUNNING_PRE_ROLL_SEC = 5`（不更動 `src/clips_scorebug.py` 任何常數）。
   - 在 `align_game_from_manifests()` 中：
     - Step A 寫入 `non_pa_event_anchors` 與空窗內插時，於 `ev_time_map[(hlabel, ev_idx)]` 補記 `baserunning_start_sec`（錨點命中為 `max(0, round(a_start) - MANIFEST_BASERUNNING_PRE_ROLL_SEC)`，內插則取內插秒數 `est`）。
     - Step B 新增第 4 迴圈組裝 `clip_type = "baserunning"`（命中 `non_pa_event_anchors` 為 `gemini_manifest` / `high`，未命中則為 `gemini_manifest_interp` / `medium`，開播前為 `pre_broadcast` / `low`）。

4. **`[MODIFY]` `src/clips_pipeline.py`、`src/import_gemini_manifest.py`**
   - `clips_pipeline.py`：資料庫寫入前呼叫 `ensure_player_video_clips_schema(conn)`；`_sync_derived_clips_from_batting()` 與 `propagate_manual_anchors()` 同步將非保護錨點之 `clip_type == "baserunning"` 納入半局前後打席區間內插同步，嚴守 `PROTECTED_ALIGN_METHODS` 與 `player_clip_overrides.csv` 最高優先權不退化鐵律；未走 Track M 的少數歷史場次（Track A/B 路徑）亦於組裝片段階段補齊 `baserunning_plays` 對齊。
   - `import_gemini_manifest.py`：於 `_evaluate_clip_calibration()` 補上 `ctype == "baserunning"` 分支（比照 `fielding` 使用 `anchor_start_sec - pre_roll` 評估，不覆寫純人工覆寫列）。

5. **`[MODIFY]` `src/export_clips_json.py`**
   - `m_entry` 新增 `"baserunning_clips": []`，當 `r["clip_type"] == "baserunning"` 時寫入。
   - `formatted_players[uid]` 新增 `"total_baserunning": sum(len(m["baserunning_clips"]) for m in matches_list)`。
   - `normalize_clips_payload()` 將 `"baserunning_clips"` 加入正規化循環以保持位元冪等測試通過。

---

### 模組 C：個人精華契約、雙索引與 MP4 組裝工具鏈

6. **`[MODIFY]` `tools/player_reel/models.py`**
   - `ClipRole = Literal["batting", "pitching", "defense", "baserunning"]`。
   - `SegmentKind = Literal["single_file", "split_subparts", "multi_pa_slice", "whole_game_slice", "raw_video_slice"]`。
   - 非 PA 跑壘切片使用既有不可變契約：`make_clip_id(match_id, role="baserunning", inning=..., half_side=..., event_index=...)` → `{match_id}_EV{inning}{T|B}_{event_index:02d}_baserunning`（不更動既有 PA 規則）。

7. **`[MODIFY]` `tools/player_reel/catalog.py`**
   - 新增 8 種跑壘標準事件碼與權重：
     - `IMPACT_WEIGHTS`：`SB: 35`、`WP_PB: 18`、`ERR_ADV: 15`、`BR_OTHER: 10`、`CS: 4`、`PO_OUT: 4`、`EARLY_LEAVE: 4`、`BR_OUT: 4`。
     - `_classify_event_text(text, role="baserunning")`：精準分類 `SB`（盜壘成功）、`CS`（盜壘失敗）、`PO_OUT`（牽制出局）、`EARLY_LEAVE`（提早離壘出局）、`BR_OUT`（其他觸殺／封殺／妨礙出局）、`WP_PB`（暴投／捕逸進壘或得分）、`ERR_ADV`（守備／牽制失誤進壘）、`BR_OTHER`（其他跑壘事件）。
     - `derive_tags(..., role="baserunning")`：產生 `stolen_base`、`caught_stealing`、`baserunning_out`、`run_scored`（含「回本壘得分」時）、`wp_pb`、`error_advance`。

8. **`[MODIFY]` `scripts/build_highlights_index.py`**
   - `_ROLE_DEDUP_PRIORITY` 加入 `"baserunning": 3`；`build_season_shards()` 的 `counts` 新增 `"baserunning": 0` 並正確累計。
   - 新增海盜進攻半局獨立跑壘片段建置邏輯：
     1. 解析 `matched_mvs` 的 `non_pa_event_anchors`（依半局分組）。
     2. 以 `match_non_pa_event()` 配對海盜進攻半局中符合 `is_standalone_baserunning_event()` 之 `match_events`（**僅收錄有精準 `start_sec` 的錨點**，實測 279 筆）。
     3. 經同半局前序打席上壘追蹤＋名冊歸戶解析 `runner_uid`（嚴格排除 `coach_pitch_888`，同隊同名安全消歧）。
     4. 計算裁切區間：`raw_start_s = max(0.0, start_sec - 2.0)`、`raw_end_s = max(raw_start_s + 5.0, end_sec + 2.0)`，`pub_t = int(round(raw_start_s))`、`pub_d = round(raw_end_s - raw_start_s, 1)`。
     5. **Per-clip 影片來源覆寫**：若該場 `public_games[mid_str]["yt_id"] != raw_vid`，於該 `baserunning` 切片加上選填 `"yt": raw_vid`（既有 PA 切片不寫此欄，預估公開索引僅增 ~35–45 KB，遠低於 2,048 KB / 300 KB gzip 紅燈閘道）。
     6. 若 `raw_videos_root` 存在對應 `{raw_vid}.mp4`（或含 `raw_vid` 檔名之影片），填入 `SegmentRef(kind="raw_video_slice", folder_name=..., rel_paths=[...], slice_start_s=raw_start_s, slice_end_s=raw_end_s)`；否則 `segment=None`（仍完整支援網頁內建 YouTube 連播）。
   - 同場跨來源切片排序依局數 `(inning, half_side)` 優先再比對 `t`，避免所有跑壘片段被擠到該場最後面。

9. **`[MODIFY]` `tools/player_reel/graphics.py`、`tools/player_reel/assembler.py`、`tools/player_reel/storage.py`、`scripts/build_player_reel.py`**
   - `graphics.py`：`_EVENT_ZH_LABELS` 補齊 8 種跑壘事件純中文標籤，`_format_lower_third_event()` 支援 `clip.role == "baserunning"` 輸出 `"{clip.inning}｜{display_name}  【跑壘】{ev_zh}"`（不含 Emoji 防字體缺字）。
   - `assembler.py`：`_build_stats_summary()` 新增盜壘統計（如 `{ev_counts['SB']} 盜壘`）。
   - `storage.py` & `build_player_reel.py`：`--role` 加入 `"baserunning"`；dry-run 角色簡稱加入 `"baserunning": "run"`；`fetch_clip_to_cache()` 支援 `raw_video_slice` 走既有 `frame_accurate_cut()`（含微調夾限）；無本地原片時優雅記錄 `SkippedClip(reason="獨立跑壘切片需掛載原完整比賽影片目錄 (--raw-videos-dir)")` 而不中止整支精華輸出。

---

### 模組 D：前端型別、Store、樣式與雙視圖 UI（`web/src/`）

10. **`[MODIFY]` `web/src/types/data.ts`、`web/src/types/highlights.ts`**
    - `data.ts`：`ClipType` 加入 `"baserunning"`；`PlayerClipMatchRecord` 新增 `baserunning_clips?: PlayerClipItem[]`（向後相容舊快取）；`PlayerClipsRecord` 新增 `total_baserunning?: number`。
    - `highlights.ts`：`HighlightClipRole` 加入 `"baserunning"`；`HighlightClipEntry` 與 `ResolvedHighlightClip` 新增選填 `yt?: string`；`PlayerHighlightFilterPreset` 新增 `"br_sb" | "br_cs" | "br_out" | "br_wp_pb" | "br_err"`；`PlayerHighlightRoleCounts` 與 `HighlightPlayerSummary` 新增 `baserunning: number`。

11. **`[MODIFY]` `web/src/core/highlights-store.ts`**
    - `ROLE_DEDUP_PRIORITY` 加入 `baserunning: 3`。
    - 新增 `BASERUNNING_EVENT_ZH` 對應表、`getClipRoleLabel("baserunning") -> "跑壘"`、`getClipEventLabel()` 支援 `跑壘・盜壘成功` 等格式。
    - `matchesPreset()` 新增 5 種跑壘子篩選（`br_sb`、`br_cs`、`br_out`、`br_wp_pb`、`br_err`）。
    - **`resolveClipPlayback()`**：`videoId` 改取 `clip.yt ?? clip.game.yt_id`。
    - `hydrate()`、`hydrateMeta()`、`mergeShard()`、`getPlayerRoleCounts()`、`getPlayersWithHighlights()` 完整處理 `baserunning` 計數與 `entry.yt` 載入。
    - `compareClipsByGameTime()`：同場次若兩片段來源影片不同（`(a.yt ?? a.game.yt_id) !== (b.yt ?? b.game.yt_id)`），依局數順序比較以維持比賽真實時序。
    - 驗證 `encodeSharedReelHash()` / `decodeSharedReelHash()` 透過既有 `RAW_CLIP_ROLE_CODE (0x0f)` 路徑無損往返編解碼 `{match_id}_EV..._baserunning`。

12. **`[MODIFY]` `web/src/views/player-clips.ts`**
    - `filterDefs` 新增 `{ mode: "baserunning", label: "僅跑壘" }`。
    - `buildColumns()` 新增 `baserunningClips` 欄位（`label: "跑壘影片連結"`）。
    - KPI 網格套用 `.kpi-grid--five`，新增第 5 張卡「跑壘影片數」（顯示獨立跑壘總數與高精度 `✦` 數）。
    - `visibleGames` 過濾、高精度統計與 UTF-8 BOM CSV 匯出同步納入 `m.baserunning_clips ?? []`（片段類型標記 `"跑壘"`）。

13. **`[MODIFY]` `web/src/views/player-reel.ts`**
    - 第一層角色篩選 `ROLE_FILTER_DEFS` 新增 `{ role: "baserunning", label: "🏃 跑壘" }`。
    - 第二層 `SUB_PRESETS_BY_ROLE` 新增 `baserunning` 6 個子篩選（全部跑壘、盜壘成功、盜壘失敗、牽制／壘間出局、暴投／捕逸進壘、失誤進壘），並於 `all` 快捷列加入「盜壘成功」。
    - KPI 網格由 `.kpi-grid--four` 升級為 `.kpi-grid--five`，新增第 5 張卡「🏃 跑壘精華數」（副標：`盜壘・暴投進壘・壘間出局`）。
    - 更新提示文案與 `roleCountMap` 映射。

14. **`[MODIFY]` `web/src/styles/tokens.css`、`web/src/styles/components.css`**
    - `tokens.css`：新增青藍色系 `--color-baserunning-accent / -soft / -border`（淺色 `#0f766e`、深色 `#2dd4bf`，支援光暗模式與 `light-dark()` Fallback，符合 WCAG AA 對比度）。
    - `components.css`：新增 `.clip-pill--baserunning` 與 `.reel-role-badge--baserunning`。

---

## 5. 驗證計畫（Verification Gates）

### 5.1 Python 離線單元與整合測試
補寫同隊同名跑者消歧、DB CHECK 遷移冪等、Track M 跑壘錨點＋內插、`highlights_index` per-clip `yt` 覆寫等測試後執行：

```powershell
.venv\Scripts\python.exe -m pytest tests/test_match_events.py tests/test_clips_manifest.py tests/test_clips_p1.py tests/test_asr_half_anchor.py tests/test_vlm_fallback.py tests/test_youtube_match.py tests/test_roster_and_catalog.py tests/test_player_reel_e2e.py tests/test_phase0_idempotent_exports.py tests/test_phase3_scale.py
```

### 5.2 實際重跑資料管線與強制閘道（依 `AGENTS.md`）

```powershell
.venv\Scripts\python.exe src/clips_pipeline.py --manifest-mode only
.venv\Scripts\python.exe src/export_clips_json.py
.venv\Scripts\python.exe scripts/build_highlights_index.py --offline-public-only
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py
.venv\Scripts\python.exe src/verify.py
```

預期驗證點：
- `data/pirates.db` 中 `player_video_clips` 新增約 1,500 筆 `clip_type = 'baserunning'`，既有 `batting` / `pitching` / `fielding` 零退化。
- `web/public/data/highlights_index.json` 與球季分片通過 `check_privacy_hygiene.py`（未超 2,048 KB / 300 KB gzip、零個資與本機路徑洩漏）。

### 5.3 前端驗證（含 Vitest 跑壘與跨源連播測試）
於 `web/src/tests/highlights.test.ts` 新增 `baserunning` 測試（含 `resolveClipPlayback` per-clip `yt` 覆寫、跑壘子篩選、`encodeSharedReelHash`/`decodeSharedReelHash` v2 往返、分片 `hydrateMeta` 計數）後執行：

```powershell
cd web; npm run typecheck; npm test; npm run build
cd ..; npx.cmd modern-web-guidance@latest legacy-scan ./web/src
```

### 5.4 手動目視驗收
1. 啟動開發伺服器 `run_web_dev.bat`：
   - **Tab 5（球員影片集合）**：切換至有盜壘與跑壘出局紀錄的球員（如黃〇軒、蔡〇宇），確認 KPI 顯示 5 格、「僅跑壘」篩選正常、跑壘膠囊為青藍色且點擊跳轉至對應原片 YouTube 秒數、匯出 CSV 包含「跑壘」列且 Excel 開啟無亂碼。
   - **Tab 3（精華影音剪輯）**：確認 KPI 顯示 5 格、`🏃 跑壘 (N)` 與 5 個跑壘子篩選正常；實測將「1 球打擊（賽事精華影片）」＋「1 球跑壘（原片影片）」一起連播與加入剪輯車，確認內建 YouTube 播放器能自動切換 `videoId` 並準確於起訖秒數間跳下一球；測試複製分享連播網址於新分頁還原無誤。
2. 切換**淺色／深色模式**與**行動版窄寬度（`< 600px`）**，確認跑壘徽章對比清晰、表格正確摺疊為卡片且標註「跑壘影片連結」。

---

## 6. Modern Web Guidance（MWG）合規要點

- **`accessibility`**：篩選切換列沿用原生 `<button type="button" aria-pressed>` 與 `role="group"`，不重複掛載鍵盤事件，同時確保觸控目標 `>= 24px` 與高對比淺／深色 `:focus-visible` 外框，避免自製非語意元件導致輔助科技失效。
- **`responsive-table`**：Tab 5 新增「跑壘影片連結」欄位時直接沿用既有 `createDataTable` 的語意 `<table>` / `<th scope="col">` 與 `@container (width < 600px)` 摺疊卡片 `--label-*` 機制，避免窄螢幕橫向擠壓或漏報欄名。
