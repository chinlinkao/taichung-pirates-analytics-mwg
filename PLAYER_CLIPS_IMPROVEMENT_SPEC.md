# 球員影片片段辨識管線（Player Clips Pipeline）進階優化規格書

> **給 Agent 的執行指引（Agent Instructions）**
> 1. 實作前請先閱讀 `PLAYER_CLIPS_IDENTIFICATION.md` 以及目標模組原始碼，確認現有資料結構與函式簽名。
> 2. 請依優先級（**P0 → P1 → P2**）分階段實作，每完成一個 Task 須執行 `pytest tests/` 確保既有測試（`test_asr_half_anchor.py`、`test_clips_p1.py`、`test_vlm_fallback.py`、`test_youtube_match.py`）皆通過且無退化（No Regression）。
> 3. 嚴格保留既有的五道 VLM 寫回防呆閘門、`PROTECTED_ALIGN_METHODS` 保護機制以及資料庫入庫冪等性。

---

## 一、優化任務優先級總覽

| 編號 | 優先級 | 任務名稱 | 主要修改檔案 | 核心目標 |
| :--- | :---: | :--- | :--- | :--- |
| **Task 1** | **P0** | 人工覆寫前置為全局硬錨點（Anchor Propagation） | `src/clips_pipeline.py`<br/>`src/clips_asr.py` | 讓 `player_clip_overrides.csv` 提前參與 DP 與夾擠內插，修 1 筆即可自動校正同半局鄰近打席 |
| **Task 2** | **P0** | 九宮格視覺時間戳烙印（Burn-in Overlay） | `src/clips_vlm_fallback.py` | 於 3×3 九宮格每格左上角烙印高對比 `[#格號 \| 秒數]`，消除 VLM 空間數格幻覺並降低升階成本 |
| **Task 3** | **P1** | 前端 Debug 模式「一鍵複製 Override CSV」工具列 | `web/src/views/player-clips.ts` | 網址帶 `?debug=1` 時，支援一鍵讀取 YouTube 播放器當前秒數並生成 CSV 列複製到剪貼簿 |
| **Task 4** | **P1** | Scorebug 狀態跳變區間 1 秒級自適應抽幀 | `src/clips_scorebug.py` | 在維持 4~5 秒粗掃的前提下，針對出局數/好壞球/半局跳變區間進行 1 秒級細抽，捕捉一球死短打席 |
| **Task 5** | **P2** | 鋁棒擊球聲高頻峰值與導播切鏡偵測 | `src/clips_asr.py`<br/>`src/clips_vlm_fallback.py` | 以 2~4.5kHz 擊球瞬態峰值與畫面切鏡直方圖突變，精準定位 `pa_end_sec` 與守備片段（`fielding`） |
| **Task 6** | **P2** | 台灣國語音韻混淆矩陣、VAD 強化與管線健檢報表 | `src/clips_asr.py`<br/>`src/clips_pipeline.py` | 建立聲韻母加權編輯距離取代硬編碼諧音，並於管線結尾輸出異常打席間距與低信心場次報表 |

---

## 二、詳細實作規格

### Task 1 (P0)：將人工覆寫（Manual Overrides）前置為全局硬錨點

#### 1. 背景與問題
目前 `apply_manual_overrides`（讀取 `data/player_clip_overrides.csv`）僅在管線末端（Step 4）覆寫單筆片段。若某盲區半局有多個低信心推估打席（如 `asr_half_interp`、`bracket_interp`、`scorebug_half_interp`），人工修正其中 1 棒後，同半局前後鄰近打席不會跟著重新對齊。

#### 2. 修改目標與邏輯
- **目標檔案**：`src/clips_pipeline.py`、`src/clips_asr.py`（必要時含 `src/clips_scorebug.py`）
- **實作細節**：
  1. **前置載入**：在進入軌道 B（`refine_clips_with_asr`）與軌道 C（`refine_clips_with_vlm_fallback`）之前，先讀取 `data/player_clip_overrides.csv` 並匹配至對應的 clip（標記 `align_method="manual_override"`, `confidence="high"`，並鎖定其 `start_sec`）。
  2. **作為 DP 與內插硬錨點**：
     - 在 `clips_asr.py :: _solve_batting_dp` 中，若某打席已具備 `manual` / `manual_override`，將其視為**必選硬錨點（Hard Anchor，分數權重設為極大值或直接固定時間點）**，強制前後打席的 DP 路徑必須滿足與此人工錨點的單調遞增約束（`start_sec` 不可倒置）。
     - 在相鄰錨點夾擠內插（`dual_track_bracket` 或半局線性重插 `_sanitize_match_clips_monotonicity`）中，將 `manual_override` 納入最高優先級邊界錨點，重新依比例分配兩個錨點之間的未命中打席時間。
     - 針對同一個 PA 衍生的 `fielding` 或 `pitching` 事件，若該打席或相鄰打席有 `manual_override`，同步依據新的打席起訖邊界更新推算。
  3. **末端保底**：保留 Step 4 原有的 `apply_manual_overrides` 作為最終保底，確保人工覆寫秒數 100% 不被任何後處理改動。

#### 3. 驗收與測試（`tests/test_clips_p1.py`）
- 新增單元測試：建立一個含 5 個打席的無 Scorebug 半局（初始皆為 `asr_half_interp`），當第 3 棒注入一筆 `manual_override` 後，驗證第 1、2 棒與第 4、5 棒的 `start_sec` 會以第 3 棒為錨點自動重新線性內插或升級為 `dual_track_bracket`，且整體維持嚴格單調遞增。

---

### Task 2 (P0)：軌道 C 九宮格視覺時間戳烙印（Burn-in Overlay）

#### 1. 背景與問題
`src/clips_vlm_fallback.py` 在將 3×3 九宮格 JPEG 送交 Gemini Vision 時，VLM 偶爾會發生空間數格幻覺（看對畫面但算錯第幾格），導致 `compute_grid_hit_rate` 偏低並觸發升階 `STRONG_VLM_MODEL` 或細掃偏移。

#### 2. 修改目標與邏輯
- **目標檔案**：`src/clips_vlm_fallback.py`
- **實作細節**：
  1. **畫面烙印（Burn-in）**：在拼接 3×3 九宮格圖片的函式中，使用 OpenCV（`cv2.rectangle` + `cv2.putText`）於每一小格（Cell 1~9）的**左上角**繪製高對比黑底黃字（或黑底白字）標籤框：
     - 格式範例：`#1 | 750s (12:30)`（同時顯示格號、絕對秒數與 `MM:SS`）。
  2. **格線強化**：在 3×3 格子之間加上 `2px ~ 4px` 的亮黃色或白色分隔線，避免相鄰格畫面融合。
  3. **Prompt 同步微調**：在 VLM Prompt 中明確指示：「每格左上角皆烙印有 `#格號 | 秒數` 標籤，請直接讀取該格左上角烙印的格號與秒數回傳，切勿自行推算格子順序」，並將 `PROMPT_VERSION` 版號遞增（或支援向後相容快取）。

#### 3. 驗收與測試（`tests/test_vlm_fallback.py`）
- 新增或更新測試：驗證九宮格生成函式能正常繪製標籤與分隔線且不拋出影像維度例外，Prompt 包含讀取左上角烙印標籤之指示。

#### 4. VLM 模型配置與跨算力池 503/429 備援鏈更新（搭配 Google AI Pro Paid Tier API）
- **目標檔案**：`src/clips_vlm_fallback.py`
- **實作細節**：
  1. 更新模型常數設定（支援透過環境變數 `GEMINI_VLM_MODEL` 與 `GEMINI_STRONG_VLM_MODEL` 覆寫）：
     - `DEFAULT_VLM_MODEL = os.getenv("GEMINI_VLM_MODEL", "gemini-3.8-flash")`
     - `STRONG_VLM_MODEL = os.getenv("GEMINI_STRONG_VLM_MODEL", "gemini-4-hydrogen")`
     - `VLM_FALLBACK_CHAIN = ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-3.5-flash-lite"]`
  2. **跨模型立即切換（Fast Failover on 503/429）**：
     - 當呼叫 Gemini API 遇到 `503 Service Unavailable`（模型過載）或 `429 Resource Exhausted` 時，除了指數退避（Exponential Backoff）外，若同一模型重試 1 次仍失敗，立即依 `VLM_FALLBACK_CHAIN` 順序切換至下一個模型 Endpoint 發送請求，避免單一模型算力池塞車導致整場管線卡死。
---

### Task 3 (P1)：前端 Debug 模式「一鍵擷取當前秒數生成 Override CSV」工具列

#### 1. 背景與問題
人工校準影片秒數時，目前需手動查詢 `event_id`、`video_id`、球員 ID、局數並換算秒數寫入 `data/player_clip_overrides.csv`，耗時且易出錯。

#### 2. 修改目標與邏輯
- **目標檔案**：`web/src/views/player-clips.ts`（及相關型別檔 `web/src/types/data.ts`）
- **實作細節**：
  1. **觸發條件**：檢測網址列參數 `window.location.search.includes('debug=1')`（或 `localStorage.getItem('clips_debug') === '1'`）。一般使用者瀏覽時完全隱藏。
  2. **UI 元件**：在 Debug 模式下，於當前播放片段控制區旁顯示：
     - **「🎯 設為起點 (複製 CSV)」**按鈕
     - **「-1s / +1s / -5s / +5s」**微調預覽按鈕
     - **「📋 匯出本場暫存覆寫 (N)」**按鈕（可累積多筆後一次複製完整 CSV 區塊）
  3. **秒數擷取與格式組裝**：
     - 優先從 YouTube IFrame API 實例呼叫 `player.getCurrentTime()` 取得精確整數秒數（`Math.floor(currentTime)`）；若無法直接取得 API 實例，提供秒數輸入框並預填當前片段 `start_sec`。
     - 嚴格依照後端 `data/player_clip_overrides.csv` 的欄位順序與格式組裝 CSV 列，並透過 `navigator.clipboard.writeText()` 複製到剪貼簿，同時在畫面上顯示 Toast 提示已複製的內容。

#### 3. 驗收標準
- 前端 `npm run build`（或 `tsc` 型別檢查）零錯誤通過。
- 未帶 `?debug=1` 時 UI 無任何變化；帶 `?debug=1` 時可點擊複製出可直接貼入 `data/player_clip_overrides.csv` 的合規 CSV 行。

---

### Task 4 (P1)：軌道 A Scorebug 狀態跳變區間之 1 秒級自適應抽幀

#### 1. 背景與問題
`src/clips_scorebug.py` 目前預設每 4～5 秒抽樣一次 OCR，導致好壞球歸零（`_find_bs_reset_near`）與出局數變化存在 `±5s` 量化誤差；且「第一球出棒就出局」的極短打席可能因 B-S 未變或維持時間過短而被漏抓。

#### 2. 修改目標與邏輯
- **目標檔案**：`src/clips_scorebug.py`
- **實作細節**：
  1. **兩階段自適應抽樣（Adaptive Two-Pass Sampling）**：
     - **Pass 1（粗抽）**：維持現有每 4～5 秒抽樣一次。
     - **Pass 2（跳變區間 1 秒級細抽）**：掃描粗抽序列，當相鄰兩個有效抽樣點 $(t_1, t_2)$ 之間發生以下任一狀態變化時：
       - `inning` 或 `half`（TOP/BOT）改變
       - `outs` 增加
       - `balls` / `strikes` 發生歸零（回到 `0-0`）或倒退
       於 $[t_1, t_2]$ 區間內自動補抽 **每秒 1 幀（1s step）** 的 Scorebug ROI 並執行 RapidOCR，將細抽結果合併回時間軸後再執行 `clean_scorebug_timeline`。
  2. **一球出局（First-Pitch Out）虛擬歸零點偵測**：
     - 在 `align_game_all_players` 分桶時，若某出局數發生跳變（例如 `0 out -> 1 out`），但下一個打席開始時好壞球原本就是 `0-0 -> 0-0` 導致無 B-S 歸零訊號，則直接以**出局數跳變完成後的穩定點 + 緩衝秒數**作為下一棒的起始錨點。
  3. **快取相容**：更新後的 `data/scorebug_cache/{video_id}.json` 需保持向後相容格式（時間戳排序）。

#### 3. 驗收與測試
- 既有 Scorebug 對齊測試全數通過。
- 新增測試驗證當狀態於 `t=100s` 與 `t=105s` 間跳變時，細抽邏輯能正確插入 `101s~104s` 的狀態並將定位精度收斂至 1~2 秒內。

---

### Task 5 (P2)：聲學擊球音（Bat Ping）峰值與導播切鏡偵測

#### 1. 背景與問題
無主播轉播場次或一球死打席缺乏語音唱名；此外守備片段（`fielding`）目前僅由 `pa_end_sec` 固定往前推 `PRE_ROLL_FIELD_SEC = 12` 秒，當打席間拖延較久時，守備片段容易切在死球等待時間。

#### 2. 修改目標與邏輯
- **目標檔案**：`src/clips_asr.py`、`src/clips_vlm_fallback.py`、`src/clips_scorebug.py`
- **實作細節**：
  1. **鋁棒擊球高頻瞬態偵測（Acoustic Bat-Contact Peak）**：
     - 撰寫輕量音訊分析輔助函式（利用現有音軌或 `ffmpeg` / `numpy` 短時傅立葉轉換 STFT）：計算 **2.0kHz ～ 4.5kHz** 頻段的短時能量突變（Spectral Flux），找出局部高頻尖峰（代表鋁棒/球棒擊球聲或裁判哨音），快取至音訊特徵檔。
  2. **導播切鏡偵測（Shot Boundary Detection）**：
     - 在 `clips_vlm_fallback.py :: refine_event_sec_with_opencv` 中，除了既有的本壘紅土亮度正規化動作峰值外，增加「全畫面 HSV 直方圖突變（Camera Cut）」偵測。在多機轉播場次中，「由外野全景切回本壘後方主視角」的切鏡點可作為極精準的 `pa_start_sec`；「由本壘主視角切往內外野全景」則對應擊球進場（In-play）瞬間。
  3. **精準化守備片段（`fielding`）起點**：
     - 若在該打席結束前 `[pa_end_sec - 25s, pa_end_sec]` 區間內偵測到明確的「擊球音峰值」或「導播切往全景瞬間」$t_{\text{hit}}$，則將該守備片段的 `start_sec` 定為 $t_{\text{hit}} - 4\text{s}$（涵蓋投手投出至擊球守備全過程），取代粗略的 `pa_end_sec - 12s`。

#### 3. 驗收與測試
- 在無音訊檔或無 OpenCV 視訊檔的離線測試環境下，能優雅退回（Graceful Fallback）至原有 `PRE_ROLL_FIELD_SEC = 12` 邏輯，不影響既有單元測試。

---

### Task 6 (P2)：軌道 B 台灣國語音韻混淆矩陣、VAD 強化與管線健檢報表

#### 1. 背景與問題
`src/clips_asr.py` 目前依靠 `pypinyin` 完全匹配與少數特例規則處理口音誤聽；當遇到未收錄的台灣國語口音（平翹舌、前後鼻音、邊鼻音混淆）時仍會漏抓。此外管線跑完後缺乏全局異常摘要報表供快速人工巡檢。

#### 2. 修改目標與邏輯
- **目標檔案**：`src/clips_asr.py`、`src/clips_pipeline.py`
- **實作細節**：
  1. **台灣國語聲韻母加權相似度（Phonetic Fuzzy Matcher）**：
     - 在 `clips_asr.py` 的 `build_player_matcher` / Tier 3 比對中，將字元拼音拆解為「聲母（Initial）」與「韻母（Final）」，實作輕量級加權音韻相似度計算：
       - 平翹舌混淆（`zh/ch/sh` ↔ `z/c/s`）：極低扣分（視為高度相近）
       - 前後鼻音混淆（`an/en/in` ↔ `ang/eng/ing`）：極低扣分
       - 邊鼻音與唇音混淆（`n` ↔ `l`、`f` ↔ `h`、`r` ↔ `l`）：低扣分
     - 當轉錄文字滑動視窗內出現「打擊/打者/棒/號」等打擊語境詞，且與該半局待上場球員姓名的音韻相似度 `>= 0.82`（且無衝突背號）時，觸發 Tier 3（85 分）命中。
  2. **Whisper 轉錄參數優化**：
     - 確保 `faster-whisper` 呼叫時預設啟用 `vad_filter=True`（搭配適當的 `min_silence_duration_ms`），從源頭減少靜音段重複 `initial_prompt` 的幻覺。
  3. **管線品質健檢報表（Pipeline Sanity Check Report）**：
     - 在 `src/clips_pipeline.py` 執行完畢時，自動於終端機印出並輸出 `data/clips_health_report.json`，列出需優先人工巡檢的異常指標：
       - 單場 `low` confidence 片段佔比 `> 40%` 之場次清單；
       - 同影片相鄰打席間隔過短（`< 12s`，疑似堆疊）或過長（`> 360s`，疑似漏抓換局）之片段清單；
       - 觸發 VLM Fallback 但 `grid_hit_rate < 0.50` 之盲區半局清單。

#### 3. 驗收與測試（`tests/test_asr_half_anchor.py` / `tests/test_clips_p1.py`）
- 新增音韻比對單元測試：測試常見台灣國語諧音（例如捲舌/非捲舌、前後鼻音誤差的球員姓名在打擊語境下）能穩定拿到 Tier 3（85 分），且遇到明確衝突背號時仍會被 `-70` 分防呆機制正確排除。