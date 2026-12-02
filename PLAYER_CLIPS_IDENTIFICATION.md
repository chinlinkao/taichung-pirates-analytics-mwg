# 球員影片片段辨識邏輯與對應程式總覽

本文件整理「台中小海盜棒球數據庫」中，將官網逐打席文字紀錄（Play-by-Play）自動定位至 YouTube 比賽影片時間軸（`start_sec`）的**完整三軌定位架構、各辨識方法（`align_method`）與信心度（`confidence`）定義、防呆機制及對應程式模組**。

---

## 一、整體流程架構

```mermaid
flowchart TD
    S0["0. 影片配對 & 官網逐打席解析<br/>youtube_match.py / match_events.py"] --> S1P["1a. 軌道 B-Pre：全片語音增量預轉錄 & 密度評估<br/>clips_pipeline.py / clips_asr.py (預設 voice_first)"]
    S0 --> S1["1b. 軌道 A：Scorebug 視覺狀態機<br/>clips_scorebug.py"]
    S1P --> S1B["混合半局骨架：可靠 SB 硬牆 + 缺失半局受約束語音重建<br/>clips_asr.py :: infer_missing_half_segments_constrained"]
    S1 --> S1B
    S1B --> S1M["前置人工硬錨點載入與同半局傳播<br/>clips_pipeline.py :: apply_manual_overrides / propagate_manual_anchors"]
    S1M --> S2["2. 軌道 B (Voice-First)：語音主導精修 + 無 SB 跨半局序貫 DP<br/>clips_asr.py :: refine_clips_with_asr / _solve_multi_half_batting_dp"]
    S2 --> S3["3. 軌道 C：Targeted VLM 九宮格時間戳烙印 + OpenCV 微調<br/>clips_vlm_fallback.py :: refine_clips_with_vlm_fallback"]
    S3 --> S4["4. 單調性淨化 + 錨點傳播 + 人工覆寫保底 + 入庫保護<br/>clips_pipeline.py :: _sanitize_match_clips_monotonicity / store_player_clips_to_db"]
    S4 --> S5["5. 匯出前端靜態 JSON & UI 呈現<br/>export_clips_json.py / web/src/views/player-clips.ts"]
```

---

## 二、前置準備：影片配對與逐打席事件萃取

| 階段 | 核心邏輯 | 對應程式與主要函式 |
|---|---|---|
| **YouTube 賽事配對** | 比對開播日期（±1 天）、層級（U8/U10/U12/U15）、對戰雙隊與海盜內戰視角；若賽後 **2～7 天**內有同標題、非分集且片長 `>= 2400s` 及原片長 `>= 1.5x` 之**補傳完整版**，透過 `_resolve_delayed_reupload_bindings` 自動取代斷播短檔。 | [youtube_match.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/youtube_match.py)<br/>`score_video_against_event` / `_resolve_delayed_reupload_bindings` |
| **逐打席事件拆解** | 解析 `myscore.games` 單場紀錄 HTML，將每個半局拆解為打席（`batting`）、投球登板／中繼換投（`pitching`）、守備處理／參與（`fielding`），並依計分板數據精準拆帳同隊同名球員（如 `蔡〇宇_2015-11` vs `蔡〇宇_2017-06`）。 | [match_events.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/match_events.py)<br/>`fetch_and_parse_matches` |

---

## 三、三軌時間軸定位方法詳細說明

### 1. 軌道 A：Scorebug 視覺狀態機對齊（[clips_scorebug.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_scorebug.py)）

- **畫面抽幀與 OCR**（`scan_video_scorebug`）：預設每 4～5 秒抽樣一次，透過 RapidOCR 辨識畫面左下角／右上角記分板（Style A 黃白／黑底計分板、Style B 簡易計分框），擷取 **局數（inning）、上下半（TOP/BOT）、出局數（outs）、好壞球（bs）**，並寫入 `data/scorebug_cache/{video_id}.json`。
- **時間軸清洗**（`clean_scorebug_timeline`）：執行 3 幀多數決、過濾孤立單幀誤抓、單調遞增半局鎖定，對缺漏半局以相鄰半局夾擠補間（`is_interpolated=True`）。多段影片依半局數或逐字稿局數比例分配（`_partition_halves_across_videos`）。
- **出局數分桶與 B-S 歸零定位**（`align_game_all_players`）：
  1. 依 `outs_delta` 將半局事件分入 `0 出局 / 1 出局 / 2 出局` 三個時間區間。
  2. 針對同出局數桶內的打席，利用相鄰好壞球歸零點（`_find_bs_reset_near`）精準切分打席起點；若無足夠好壞球變化，則於該出局數區間內依事件比例推算。
  3. **前置緩衝（Pre-roll）**：打席 `PRE_ROLL_PA_SEC = 5` 秒、投球 `PRE_ROLL_PITCH_SEC = 5` 秒、守備 `PRE_ROLL_FIELD_SEC = 12` 秒（由 `pa_end_sec` 往前推）。

### 2. 軌道 B-0 & B：faster-whisper 全片語音優先精修（[clips_asr.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_asr.py)）

- **語音轉錄與純音軌快取（預設 `--asr-mode voice_first`）**：
  - 依序優先讀取 `CLIPS_AUDIO_CACHE_DIR` / `data/audios/` 純音軌（`.m4a`，可由 `scripts/download_match_audios.py` 本機批次抓取後同步 Google Drive），次選 `CLIPS_VIDEO_CACHE_DIR` 預載影片，最後才呼叫 `yt-dlp`。
  - 使用 `faster-whisper`（CPU 預設 `base`，CUDA 自動升級 `large-v3-turbo` 並透過 `BatchedInferencePipeline` 加速）增量補齊全片 `(0, duration_sec)` 缺漏區段至 `data/transcripts/{video_id}.json`，並以 `_is_prompt_hallucination` 濾除靜音段詞表幻覺。
- **語音密度自適應分流（`compute_speech_quality`）**：計算區間內有效語音密度（門檻 `>= 2.5 seg/min` 且 `>= 45 chars/min`）；無播報／靜音場次自動退回軌道 A＋軌道 C 為主，避免雜訊誤配。
- **軌道 B-0（混合半局骨架重建）**（`infer_missing_half_segments_constrained` / `infer_half_segments_from_transcript`）：
  - 保留可靠 Scorebug 半局（`not is_interpolated and sample_count >= 10`）為不可移動硬牆；針對部分缺失或零 Scorebug 區間，以 `_HALF_CUE_RE` 萃取半局 `START / END / MENTION` 錨點（抑制先發唱名區間），在硬牆夾限內以全局單調 DP 重建各半局起訖。
- **球員與事件語音比對器**（`build_player_matcher` / `_find_player_matches_in_text` / `_find_pa_result_matches`）：
  - **Tier 1（100 分）**：同音姓氏＋尾字拼音（`pypinyin`）。
  - **Tier 2（90 分）**：明確背號（支援國字與阿拉伯數字，且排除 `90、16號` 這類十位數頓號斷裂誤判）。
  - **Tier 3（85 分）**：模糊拼音＋打擊語境（修正如 `高〇展` 聽成 `高硬仔`）。
  - **Tier 4/5（80 / 68 分）**：棒次＋姓氏拼音，或明確棒次打擊唱名。
  - **結果詞比對（`62–72` 分）**：僅在缺乏姓名命中時作為輔助（`RESULT_PRE_ROLL_SEC = 18.0` 秒）。
  - **防誤配機制**：
    - `_has_conflicting_explicit_jersey`：鄰近出現其他明確背號（如對手 22 號）時重扣 `-70` 分排除跨隊誤配。
    - `_detect_all_intro_spans`：偵測並跳過 45 秒內含 4 個以上守備角色／先發名單介紹的播報段。
- **三通道獨立精修（`voice_first` 有播報時放寬直接覆寫 `scorebug_anchor`）**：
  1. **打席全局 DP 與跨半局序貫 DP**（`_solve_batting_dp` / `_solve_multi_half_batting_dp`）：
     - 可靠 Scorebug 半局在半局內求解單調遞增最大總分序列；連續無可靠 Scorebug 半局則改以「跨半局序貫全域 DP」從區段開頭逐打序聯立求解（跨半局強制 `>= 60s * half_diff` 換局間距），解決半局切窗漂移漏抓並反推校正半局邊界。
     - 具播報語音時允許直接覆寫 `scorebug_anchor`；`manual` / `manual_override` 永遠鎖定為必選硬錨點（`node_score = 1_000_000.0`）。相鄰錨點間距合理（`>= 28s/PA`）的未命中打席夾擠升級為 `dual_track_bracket`，`1局上` 開頭漏錄標記為 `pre_broadcast`。
  2. **投球獨立通道**（`_refine_pitching_clips`）：永遠保留可靠 `scorebug_half_start` 先發開局與 `manual` / `manual_override`；`voice_first` 具播報時優先精修中繼換投（`scorebug_reliever_entry`）及無 Scorebug 場先發／中繼。
  3. **守備雙通道**（`_refine_fielding_clips`）：同步對齊我方守備員或對方打者（含「壘上跑者…」跑壘出局）；`voice_first` 具播報時放寬由雙通道直接精修覆寫 `scorebug_anchor`，僅保留 `manual` / `manual_override` 與既有 `dual_track`。

### 3. 軌道 C：Targeted VLM 九宮格時間戳烙印 ＋ OpenCV 動作微調（[clips_vlm_fallback.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_vlm_fallback.py)）

僅針對「無可靠 Scorebug（或半局內多數為低信心）且 ASR 雙軌覆蓋率 `< 50%`」的盲區半局觸發，快取於 `data/vlm_cache/{video_id}.json`（目前為 `PROMPT_VERSION = "v3"`，並向後相容讀取 `*_v2` 舊快取）：

- **盲區偵測與切窗**（`detect_blind_windows`）：
  - 具可靠 Scorebug（非插值且 `sample_count >= 10`）之半局強制獨立切為單半局硬邊界視窗，絕不與鄰局合併；
  - 真正無 Scorebug 的連續盲區禁止被插值鄰局提前截斷，超過 `1080s`（12 張九宮格）時透過 `_split_oversized_no_sb_window` 依打席權重切分。
- **九宮格視覺時間戳烙印（Burn-in Overlay）與兩階段品質升階**（`refine_clips_with_vlm_fallback`）：
  1. **時間戳烙印與格線強化**：組裝 3×3 九宮格 JPEG（維持 `720×1278` 總尺寸）時，於相鄰格邊界繪製 `3px` 亮黃色分隔線，並於每小格左上角繪製黑底亮黃字標籤 `[#格號 | 秒數 (MM:SS)]`（例如 `#1 | 750s (12:30)`）；Prompt 明確指示 VLM 直接讀取左上角烙印格號與秒數回傳，消除空間數格幻覺。
  2. **API 呼叫、金鑰載入與跨算力池 503/429 快速切換**：
     - 透過 `google-genai` **Interactions API**（`client.interactions.create`）呼叫 Gemini Vision（優先從 `GEMINI_API_KEY` / `GOOGLE_API_KEY` 環境變數或專案根目錄 `.env` 載入）。
     - 模型常數支援環境變數覆寫：`DEFAULT_VLM_MODEL`（預設 `gemini-3.8-flash`，支援 `GEMINI_VLM_MODEL`）、`STRONG_VLM_MODEL`（預設 `gemini-4-hydrogen`，支援 `GEMINI_STRONG_VLM_MODEL`）、`VLM_FALLBACK_CHAIN`（`gemini-3.8-flash` → `gemini-4-hydrogen` → `gemini-3.5-flash-lite`，向後相容別名 `FALLBACK_VLM_MODELS`）。
     - **Fast Failover on 503/429**：遭遇 `503 Service Unavailable`（模型過載）或 `429 Resource Exhausted` 時採指數退避（`2s → 4s → 8s`，上限 `30s`），同一模型重試 1 次仍失敗即刻依 `VLM_FALLBACK_CHAIN` 切換至下一個模型 Endpoint（404 亦直接切換），避免單一算力池塞車導致整場管線卡死。
  3. **粗掃與品質升階（每 10 秒 1 格，3×3 JPEG）**：連同官網事件、可靠 Scorebug 邊界、已知保護錨點與濾除幻覺後的逐字稿關鍵句送交 `DEFAULT_VLM_MODEL`（`gemini-3.8-flash`）；若粗掃抽樣點吻合率（`compute_grid_hit_rate`）`< 0.50` 或缺漏率 `> 0.35`，自動升階改由 `STRONG_VLM_MODEL`（`gemini-4-hydrogen`，備援鏈 `VLM_FALLBACK_CHAIN`: `gemini-3.8-flash` → `gemini-4-hydrogen` → `gemini-3.5-flash-lite`）重掃一次。
  4. **局部細掃（每 3 秒 1 格）**：針對 `needs_fine_scan` 或間隔 `< 35s` 之緊湊群組（`_build_fine_clusters`）分批詢問目標事件，並透過 `_merge_fine_cluster_results` 僅合併合規目標事件，絕不覆寫未掃事件。
  5. **OpenCV 局部微調**（`refine_event_sec_with_opencv`）：於 `±5s` 內以紅土亮度正規化抗雲影模型偵測本壘打擊區／內野動作峰值微調。
- **五道寫回防呆閘門**（`_apply_vlm_alignment_to_clips`）：
  1. 跳過 `PROTECTED_ALIGN_METHODS`（含 `manual`、`manual_override`、`dual_track`、`dual_track_bracket`、`scorebug_anchor`、`scorebug_half_start`、`scorebug_reliever_entry`、`pre_broadcast`）且僅寫入視窗白名單內半局；
  2. VLM 未回傳事件（`matched_by_vlm=False`）保留原值不堆疊；
  3. 不得超出本局可靠 Scorebug ±25s（首位投手與起點差不得 `> 30s`）；
  4. 不得落入他局可靠 Scorebug 區間；
  5. 不得與同場保護錨點倒置 `> 15s`，且原 `high` 片段偏移 `> 60s` 拒絕覆寫。

### 4. 前置硬錨點傳播、單調性淨化與入庫保護（[clips_pipeline.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_pipeline.py)）

- **前置人工硬錨點與同半局傳播**（`apply_manual_overrides` / `propagate_manual_anchors`）：
  - 在軌道 A 完成後、進入軌道 B（ASR）與軌道 C（VLM）之前，優先讀取 `data/player_clip_overrides.csv` 套用 `manual_override`（`confidence="high"`）；
  - 呼叫 `propagate_manual_anchors` 將人工覆寫作為最高優先級邊界錨點，針對同半局相鄰錨點間的未命中低信心打席執行比例夾擠內插，並由 `_sync_derived_clips_from_batting` 同步推算同 PA 衍生的 `fielding` 與 `pitching` 片段時間。
- **全局單調性淨化**（`_sanitize_match_clips_monotonicity`）：對每場同影片打席檢查半局邊界（±45s）並以加權 LIS 剔除造成 `>30s` 倒置的離群 `dual_track` 錨點（`manual` / `manual_override` 權重設為 `10000`、`dual_track` 權重為 `1`，絕不剔除人工錨點），改採夾擠或半局線性重插，完成後再同步更新衍生守備與投球片段。
- **入庫冪等與防退化保護**（`store_player_clips_to_db`）：
  - VLM 永遠不得覆寫既有 `PROTECTED_ALIGN_METHODS`；
  - 保留舊版較高信心度時，若舊秒數越出本次半局邊界 ±45s 或造成同影片打席 `>30s` 倒置，自動撤銷保留改用本次一致結果；
  - 管線末端再次執行 `apply_manual_overrides` 作為最終保底（確保人工覆寫 100% 不被任何步驟改動），並支援 `--reset-vlm` 回退舊版 VLM 結果。

---

## 四、`align_method` 與 `confidence` 完整對照表

| `align_method` | `confidence` | 產出模組／軌道 | 意義與觸發條件 |
|---|---|---|---|
| `manual` / `manual_override` | `high` | `clips_pipeline.py` | `data/player_clip_overrides.csv` 人工校準（前置為全局硬錨點參與 DP 與同半局夾擠、末端保底，永不被覆寫） |
| `dual_track` | `high` | `clips_asr.py`（軌道 B） | Scorebug／半局區間 ＋ Whisper 語音唱名／關鍵詞 DP 精準鎖定（前端標示 `✦`） |
| `vlm_cv_refined` | `high` / `medium` | `clips_vlm_fallback.py`（軌道 C） | 盲區九宮格 VLM 定位 ＋ OpenCV 動作微調（遇同秒堆疊或低吻合率降為 `medium`） |
| `vlm_fallback` | `high` / `medium` | `clips_vlm_fallback.py`（軌道 C） | 盲區九宮格 VLM 定位（無 OpenCV 微調或無細部事件匹配） |
| `scorebug_anchor` | `high` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 好壞球歸零或精確出局邊界鎖定 |
| `scorebug_half_start` | `high` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 偵測之半局開打投球起點 |
| `scorebug_reliever_entry` | `high` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 中繼投手登板時點 |
| `scorebug_bs_reset` | `high` | `clips_scorebug.py`（軌道 A） | 單純由好壞球歸零鎖定之事件 |
| `dual_track_bracket` | `medium` | `clips_asr.py`（軌道 B） | 夾在兩筆 `dual_track` 或人工硬錨點間、且平均間距 `>= 28s/PA` 之線性內插 |
| `asr_half_start` | `medium` | `clips_scorebug.py`（軌道 B-0） | 由 ASR 重建半局之首位投手起點 |
| `scorebug_anchor_interp` | `medium` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 出局數區間內依事件順序線性推算 |
| `scorebug_half_interp` | `low` | `clips_scorebug.py`（軌道 A） | Scorebug 僅知半局起訖（無有效出局分桶）之線性推估 |
| `asr_half_interp` | `low` | `clips_scorebug.py`（軌道 B-0） | 由 ASR 重建半局起訖後依事件序線性推估 |
| `bracket_interp` | `low` | `clips_scorebug.py`（軌道 A） | Scorebug 缺漏半局由前後半局夾擠推估 |
| `pre_broadcast` | `low` | `clips_asr.py`（軌道 B） | 1 上開頭前段漏錄（開播前已結束，暫指片頭 `00:00`） |

---

## 五、管線與前端對應檔案索引

| 類別 | 檔案 | 職責 |
|---|---|---|
| **主整合管線** | [src/clips_pipeline.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_pipeline.py) | 串接官網解析 → 軌道 A → 前置人工硬錨點傳播 → 軌道 B → 軌道 C → 單調性淨化 → 人工保底 → 入庫 → 匯出 JSON |
| **軌道 A** | [src/clips_scorebug.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_scorebug.py) | 影片下載、Scorebug OCR 狀態機、時間軸清洗與初版對齊 |
| **軌道 B / B-0** | [src/clips_asr.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_asr.py) | `faster-whisper` 轉錄、幻覺過濾、無 Scorebug 半局重建、含硬錨點三通道 DP 精修 |
| **軌道 C** | [src/clips_vlm_fallback.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_vlm_fallback.py) | 盲區切窗、九宮格拼接（時間戳烙印＋亮黃格線）、Gemini Interactions API 粗/細掃、503/429 跨算力池快速備援、OpenCV 微調與五道防呆 |
| **靜態匯出** | [src/export_clips_json.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/export_clips_json.py) | 由 SQLite `player_video_clips` 匯出 `web/public/data/player-clips.json` |
| **前端呈現** | [web/src/types/data.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/types/data.ts) / [web/src/views/player-clips.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/views/player-clips.ts) | 定義 `ClipAlignMethod`（含 `manual_override`）型別與片段標籤、Confidence Tooltip 及 `pre_broadcast` 提示 |
| **單元測試** | [tests/test_asr_half_anchor.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_asr_half_anchor.py) / [tests/test_clips_p1.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_clips_p1.py) / [tests/test_vlm_fallback.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_vlm_fallback.py) / [tests/test_youtube_match.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_youtube_match.py) | 涵蓋補傳替換、半局重建、硬錨點傳播與 DP 防呆、九宮格烙印、VLM 局部細掃與入庫保護的離線測試 |

---

## 六、進階優化實施進度（對照 [PLAYER_CLIPS_IMPROVEMENT_SPEC.md](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/PLAYER_CLIPS_IMPROVEMENT_SPEC.md)）

| 任務 | 優先級 | 狀態 | 說明 |
|---|---|---|---|
| **Task 1：人工覆寫前置為全局硬錨點** | P0 | ✅ 已實作 | 前置載入 `manual_override`、同半局夾擠內插、衍生守備/投球同步、`DP` 硬錨點與單調性保護 |
| **Task 2：九宮格視覺時間戳烙印** | P0 | ✅ 已實作 | 左上角烙印 `[#格號 \| 秒數 (MM:SS)]`、`3px` 亮黃格線、`PROMPT_VERSION = "v3"`、升級至 `interactions.create`，並更新 VLM 模型配置（`gemini-3.8-flash` / `gemini-4-hydrogen` / `VLM_FALLBACK_CHAIN`）與 503/429 跨算力池快速切換 |
| **Task 3：前端 Debug 模式複製 Override CSV** | P1 | ⏳ 待實作 | 預計於 `?debug=1` 模式下提供擷取秒數與一鍵複製 CSV 列 |
| **Task 4：Scorebug 跳變區間 1 秒級自適應抽幀** | P1 | ⏳ 待實作 | 預計針對 B-S／出局數／換局跳變區間補抽 1s 級細幀 |
| **Task 5：鋁棒擊球聲峰值與導播切鏡偵測** | P2 | ⏳ 待實作 | 預計優化無語音打席與守備片段（`fielding`）起點 |
| **Task 6：台灣國語音韻混淆矩陣、VAD 與健檢報表** | P2 | ⏳ 待實作 | 預計擴充聲韻母加權比對與輸出管線健檢報表 |
