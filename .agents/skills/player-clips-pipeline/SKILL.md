---
name: player-clips-pipeline
description: 台中小海盜棒球數據庫「球員影片片段三軌時間軸辨識管線」開發與維護規範。當任務涉及修改或除錯 clips_pipeline.py、clips_scorebug.py、clips_asr.py、clips_vlm_fallback.py、youtube_match.py、match_events.py、export_clips_json.py、player-clips.ts 或處理打席/投球/守備 start_sec 對齊邏輯與測試時，必須載入此技能。
---

# 球員影片片段三軌辨識管線（Player Clips Pipeline）核心規範

在修改本專案的影片片段時間軸對齊系統時，請先參閱專案根目錄的 `PLAYER_CLIPS_IDENTIFICATION.md`，並嚴格遵守以下架構約束與防呆鐵律：

## 1. 三軌架構與資料流不可逆原則
1. **軌道 A（`src/clips_scorebug.py`）**：
   - 負責 RapidOCR 計分板掃描、3 幀多數決清洗（`clean_scorebug_timeline`）、出局數分桶與 B-S 歸零定位（`_find_bs_reset_near`）。
   - 快取路徑：`data/scorebug_cache/{video_id}.json`。
   - 前置緩衝常數不可任意刪改：`PRE_ROLL_PA_SEC = 5`、`PRE_ROLL_PITCH_SEC = 5`、`PRE_ROLL_FIELD_SEC = 12`。
2. **軌道 B-0 & B（`src/clips_asr.py`）**：
   - 負責 `faster-whisper` 語音轉錄、靜音段 `initial_prompt` 幻覺過濾（`_is_prompt_hallucination`）、無 Scorebug 半局重建（`infer_half_segments_from_transcript`）及打席/投球/守備三通道 DP 精修（`_solve_batting_dp`）。
   - 快取路徑：`data/transcripts/{video_id}.json`。
   - 必須保留防誤配機制：衝突背號重扣 `-70` 分（`_has_conflicting_explicit_jersey`）與先發唱名區間跳過（`_detect_all_intro_spans`）。
3. **軌道 C（`src/clips_vlm_fallback.py`）**：
   - 僅針對「無可靠 Scorebug 且 ASR 雙軌覆蓋率 `< 50%`」的盲區半局觸發。
   - 快取路徑：`data/vlm_cache/{video_id}.json`（若變更 Prompt 格式，必須更新 `PROMPT_VERSION`）。
   - 模型配置：預設使用 `gemini-3.8-flash`（或環境變數 `GEMINI_VLM_MODEL`），備援與升階鏈包含 `gemini-4-hydrogen` 與 `gemini-3.5-flash-lite`。嚴禁退回已棄用的 `gemini-1.5-*` 模型。

## 2. 絕對不可破壞的防呆鐵律（Safety Invariants）
- **保護錨點（`PROTECTED_ALIGN_METHODS`）**：
  - `manual`、`manual_override`、`dual_track`、`scorebug_anchor`、`scorebug_half_start` 等高信心錨點，**永遠不得被軌道 C（VLM）覆寫**。
- **VLM 五道寫回防呆閘門（`_apply_vlm_alignment_to_clips`）**：
  1. 僅寫入視窗白名單內半局且跳過 `PROTECTED_ALIGN_METHODS`；
  2. `matched_by_vlm=False` 時保留原值不堆疊；
  3. 不得超出本局可靠 Scorebug ±25s（首位投手與起點差 `<= 30s`）；
  4. 不得落入他局可靠 Scorebug 區間；
  5. 不得與同場保護錨點倒置 `> 15s`，且原 `high` 片段偏移 `> 60s` 時拒絕覆寫。
- **全局單調性與入庫防退化（`src/clips_pipeline.py`）**：
  - 修改任何對齊演算法後，必須經過 `_sanitize_match_clips_monotonicity`（加權 LIS 剔除 `>30s` 倒置離群點）。
  - `data/player_clip_overrides.csv` 為最高優先級人工覆寫，任何自動流程皆不可覆蓋。

## 3. 前後端型別同步契約
- 若在後端新增或修改任何 `align_method`（如 `vlm_cv_refined`、`dual_track_bracket`、`pre_broadcast`），**必須同步更新**：
  1. `web/src/types/data.ts` 中的 `ClipAlignMethod` 型別定義；
  2. `web/src/views/player-clips.ts` 中的標籤渲染與 Tooltip 說明。

## 4. 驗證與測試 SOP（每次修改後必跑）
完成任何程式碼修改後，Agent 必須依序執行以下指令驗證，確認全數通過才算完成任務：
1. **離線單元測試**：
   ```bash
   pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py
   ```
2. **前端型別檢查**（若有動到 `export_clips_json.py` 或 `web/`）：
   ```bash
   cd web && npm run build
   ```