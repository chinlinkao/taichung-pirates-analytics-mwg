# 球員影片片段辨識邏輯與對應程式總覽

本文件整理「台中小海盜棒球數據庫」中，將官網逐打席文字紀錄（Play-by-Play）自動定位至 YouTube 比賽影片時間軸（`start_sec`）的**完整三軌定位架構、各辨識方法（`align_method`）與信心度（`confidence`）定義、防呆機制及對應程式模組**。

---

## 一、整體流程架構

```mermaid
flowchart TD
    S0["0. 影片配對 & 官網逐打席解析<br/>youtube_match.py / match_events.py"] --> S1["1. 軌道 A：Scorebug 視覺狀態機<br/>clips_scorebug.py"]
    S1 -->|"Scorebug 無法辨識 (零偵測)"| S1B["軌道 B-0：ASR 半局時間軸重建<br/>clips_asr.py :: infer_half_segments_from_transcript"]
    S1 --> S2["2. 軌道 B：faster-whisper 語音雙軌精修<br/>clips_asr.py :: refine_clips_with_asr"]
    S1B --> S2
    S2 --> S3["3. 軌道 C：Targeted VLM 九宮格 + OpenCV 微調<br/>clips_vlm_fallback.py :: refine_clips_with_vlm_fallback"]
    S3 --> S4["4. 全局單調性淨化 + 人工覆寫 + 入庫保護<br/>clips_pipeline.py :: _sanitize_match_clips_monotonicity / store_player_clips_to_db"]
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

### 2. 軌道 B-0 & B：faster-whisper 語音雙軌精修（[clips_asr.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_asr.py)）

- **語音轉錄**：針對低信心區間或零 Scorebug 影片以 `faster-whisper`（預設 `base`）轉錄至 `data/transcripts/{video_id}.json`，並透過 `_is_prompt_hallucination` 濾除靜音段重複 `initial_prompt` 的詞表幻覺（如「常見詞彙、四壘手…」）。
- **軌道 B-0（無 Scorebug 半局重建）**（`infer_half_segments_from_transcript`）：
  - 以 `_HALF_CUE_RE`（含「一句下半」等誤字容錯）萃取半局 `START / END / MENTION` 錨點，抑制過早孤立 `END` 誤聽與賽前先發唱名區間（`_detect_lineup_intro_span_sec`），再用全局單調 DP 重建各半局起訖。
- **球員與事件語音比對器**（`build_player_matcher` / `_find_player_matches_in_text` / `_find_pa_result_matches`）：
  - **Tier 1（100 分）**：同音姓氏＋尾字拼音（`pypinyin`）。
  - **Tier 2（90 分）**：明確背號（支援國字與阿拉伯數字，且排除 `90、16號` 這類十位數頓號斷裂誤判）。
  - **Tier 3（85 分）**：模糊拼音＋打擊語境（修正如 `高〇展` 聽成 `高硬仔`）。
  - **Tier 4/5（80 / 68 分）**：棒次＋姓氏拼音，或明確棒次打擊唱名。
  - **結果詞比對（`62–72` 分）**：僅在缺乏姓名命中時作為輔助（`RESULT_PRE_ROLL_SEC = 18.0` 秒）。
  - **防誤配機制**：
    - `_has_conflicting_explicit_jersey`：鄰近出現其他明確背號（如對手 22 號）時重扣 `-70` 分排除跨隊誤配。
    - `_detect_all_intro_spans`：偵測並跳過 45 秒內含 4 個以上守備角色／先發名單介紹的播報段。
- **三通道獨立精修**：
  1. **打席全局 DP**（`_solve_batting_dp`）：求解半局單調遞增最大總分序列；跳棒 `gap_idx >= 3` 須滿足平均每打席 `>= 30s` 之物理間距。相鄰雙軌錨點間距合理（`>= 28s/PA`）的未命中打席夾擠升級為 `dual_track_bracket`。若 `1局上` 前 `>= 3` 棒未命中且物理上無法塞入首錨點前，標記為 `pre_broadcast`。
  2. **投球獨立通道**（`_refine_pitching_clips`）：先發／換投語境比對。
  3. **守備雙通道**（`_refine_fielding_clips`）：同步對齊我方守備員或對方打者（含「壘上跑者…」跑壘出局）。

### 3. 軌道 C：Targeted VLM 九宮格 ＋ OpenCV 動作微調（[clips_vlm_fallback.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_vlm_fallback.py)）

僅針對「無可靠 Scorebug（或半局內多數為低信心）且 ASR 雙軌覆蓋率 `< 50%`」的盲區半局觸發，快取於 `data/vlm_cache/{video_id}.json`（目前為 `PROMPT_VERSION = "v2"`）：

- **盲區偵測與切窗**（`detect_blind_windows`）：
  - 具可靠 Scorebug（非插值且 `sample_count >= 10`）之半局強制獨立切為單半局硬邊界視窗，絕不與鄰局合併；
  - 真正無 Scorebug 的連續盲區禁止被插值鄰局提前截斷，超過 `1080s`（12 張九宮格）時透過 `_split_oversized_no_sb_window` 依打席權重切分。
- **兩階段九宮格＋品質自動升階**（`refine_clips_with_vlm_fallback`）：
  1. **粗掃（每 10 秒 1 格，3×3 JPEG）**：連同官網事件、可靠 Scorebug 邊界、已知保護錨點與濾除幻覺後的逐字稿關鍵句送交 `gemini-3.5-flash-lite`；若粗掃抽樣點吻合率（`compute_grid_hit_rate`）`< 0.50` 或缺漏率 `> 0.35`，自動升階改由 `STRONG_VLM_MODEL`（`gemini-3.8-flash`，含 503/429 備援鏈）重掃一次。
  2. **局部細掃（每 3 秒 1 格）**：針對 `needs_fine_scan` 或間隔 `< 35s` 之緊湊群組（`_build_fine_clusters`）分批詢問目標事件，並透過 `_merge_fine_cluster_results` 僅合併合規目標事件，絕不覆寫未掃事件。
  3. **OpenCV 局部微調**（`refine_event_sec_with_opencv`）：於 `±5s` 內以紅土亮度正規化抗雲影模型偵測本壘打擊區／內野動作峰值微調。
- **五道寫回防呆閘門**（`_apply_vlm_alignment_to_clips`）：
  1. 跳過 `PROTECTED_ALIGN_METHODS` 且僅寫入視窗白名單內半局；
  2. VLM 未回傳事件（`matched_by_vlm=False`）保留原值不堆疊；
  3. 不得超出本局可靠 Scorebug ±25s（首位投手與起點差不得 `> 30s`）；
  4. 不得落入他局可靠 Scorebug 區間；
  5. 不得與同場保護錨點倒置 `> 15s`，且原 `high` 片段偏移 `> 60s` 拒絕覆寫。

### 4. 後處理、單調性淨化與入庫保護（[clips_pipeline.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_pipeline.py)）

- **全局單調性淨化**（`_sanitize_match_clips_monotonicity`）：對每場同影片打席檢查半局邊界（±45s）並以加權 LIS 剔除造成 `>30s` 倒置的離群 `dual_track` 錨點，改採夾擠或半局線性重插。
- **入庫冪等與防退化保護**（`store_player_clips_to_db`）：
  - VLM 永遠不得覆寫既有 `PROTECTED_ALIGN_METHODS`；
  - 保留舊版較高信心度時，若舊秒數越出本次半局邊界 ±45s 或造成同影片打席 `>30s` 倒置，自動撤銷保留改用本次一致結果；
  - 支援 `--reset-vlm` 回退舊版 VLM 結果，以及透過 `data/player_clip_overrides.csv` 套用最高優先級人工覆寫（`apply_manual_overrides`）。

---

## 四、`align_method` 與 `confidence` 完整對照表

| `align_method` | `confidence` | 產出模組／軌道 | 意義與觸發條件 |
|---|---|---|---|
| `manual` / `manual_override` | `high` | `clips_pipeline.py` | `data/player_clip_overrides.csv` 人工校準（最高優先，永不被覆寫） |
| `dual_track` | `high` | `clips_asr.py`（軌道 B） | Scorebug／半局區間 ＋ Whisper 語音唱名／關鍵詞 DP 精準鎖定（前端標示 `✦`） |
| `vlm_cv_refined` | `high` / `medium` | `clips_vlm_fallback.py`（軌道 C） | 盲區九宮格 VLM 定位 ＋ OpenCV 動作微調（遇同秒堆疊或低吻合率降為 `medium`） |
| `vlm_fallback` | `high` / `medium` | `clips_vlm_fallback.py`（軌道 C） | 盲區九宮格 VLM 定位（無 OpenCV 微調或無細部事件匹配） |
| `scorebug_anchor` | `high` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 好壞球歸零或精確出局邊界鎖定 |
| `scorebug_half_start` | `high` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 偵測之半局開打投球起點 |
| `scorebug_reliever_entry` | `high` | `clips_scorebug.py`（軌道 A） | 可靠 Scorebug 中繼投手登板時點 |
| `scorebug_bs_reset` | `high` | `clips_scorebug.py`（軌道 A） | 單純由好壞球歸零鎖定之事件 |
| `dual_track_bracket` | `medium` | `clips_asr.py`（軌道 B） | 夾在兩筆 `dual_track` 錨點間、且平均間距 `>= 28s/PA` 之線性內插 |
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
| **主整合管線** | [src/clips_pipeline.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_pipeline.py) | 串接官網解析 → 軌道 A → 軌道 B → 軌道 C → 單調性淨化 → 人工覆寫 → 入庫 → 匯出 JSON |
| **軌道 A** | [src/clips_scorebug.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_scorebug.py) | 影片下載、Scorebug OCR 狀態機、時間軸清洗與初版對齊 |
| **軌道 B / B-0** | [src/clips_asr.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_asr.py) | `faster-whisper` 轉錄、幻覺過濾、無 Scorebug 半局重建、三通道 DP 精修 |
| **軌道 C** | [src/clips_vlm_fallback.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/clips_vlm_fallback.py) | 盲區切窗、九宮格拼接、Gemini Vision 粗/細掃、OpenCV 局部微調與五道防呆 |
| **靜態匯出** | [src/export_clips_json.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/export_clips_json.py) | 由 SQLite `player_video_clips` 匯出 `web/public/data/player-clips.json` |
| **前端呈現** | [web/src/types/data.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/types/data.ts) / [web/src/views/player-clips.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/views/player-clips.ts) | 定義 `ClipAlignMethod` 型別與片段標籤、Confidence Tooltip 及 `pre_broadcast` 提示 |
| **單元測試** | [tests/test_asr_half_anchor.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_asr_half_anchor.py) / [tests/test_clips_p1.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_clips_p1.py) / [tests/test_vlm_fallback.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_vlm_fallback.py) / [tests/test_youtube_match.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tests/test_youtube_match.py) | 涵蓋補傳替換、半局重建、DP 防呆、VLM 局部細掃與入庫保護的離線測試 |
