# `baseball-pa-highlight-clipper-gemini-vm` 程式架構與運行邏輯文件

## 1\. 專案概覽與設計目標

`baseball-pa-highlight-clipper-gemini-vm` 是一套專為 **Gemini VM 沙盒環境**設計的棒球全場比賽「每打席最終結果（Terminal Plate Appearance, PA）」自動化精華剪輯管線。

### 核心設計目標

1. **免外部 API Key 的混合架構**：在本地 VM 以 Python \+ FFmpeg \+ OpenCV \+ `yt-dlp` 完成音訊/視覺預篩、代理分段與高畫質渲染，將多模態判讀直接交由原生 VM Subagent（`view_file`）處理。  
2. **支援純視覺／無音訊／無計分板固定機位比賽**：內建純視覺模式（`pure_visual_mode`）、兩段式抽幀追蹤（`0.25 fps` 粗掃 → `2–3 fps` 高幀率追蹤）、720p/1080p 上半部遠景放大（`far_field_upper` ROI），以及強制四項客觀視覺證據清單與「待確認（`needs_review`）」盲區標註機制。  
3. **防止長片視覺幻覺與時間飄移**：採用「**半局優先語意分段（Half-Inning-First，`<=150s` 上限、`18s` 重疊）**」搭配「**Stage 1 / Stage 1.6 嚴格全新 Subagent 隔離（Fresh Subagent Isolation，全面禁用 `send_message` 重用）**」。  
4. **官方逐球紀錄 16 道硬卡控對帳**：若提供 `myscore.games` 等官方逐球紀錄，透過決定性解析器與 16 道硬卡控（Hard Gates）自動揪出漏抓、錯位、跑壘出局誤收、得分截斷與同側打者撿棒誤判，未通過前阻擋高畫質渲染。  
5. **雲端硬碟自動歸檔與大檔無損分段備援**：成片超過 `6.5 MB` 時自動以 FFmpeg `-c copy` 無損切分為 `<=6.2 MB` 區段並附上 `concat_list.txt`，確保穩定上傳至 Google Drive。

---

## 2\. 專案目錄結構與模組總覽

全專案共 11 個檔案（約 3,891 行），由流程規格書（`SKILL.md`）與 10 支 Python 模組構成：

| 檔案路徑 | 行數 | 角色定位 | 核心職責 |
| :---- | ----: | :---- | :---- |
| `SKILL.md` | 162 | 流程編排規格書 | 定義 Stage 0–3 完整作業流程、純視覺 5 步驟 Subagent 提示詞模板、Subagent 波次隔離規範與 Drive 歸檔協定 |
| `scripts/config.py` | 265 | 共用設定與工具庫 | 11 種打席事件中文標籤、純視覺終結判準、4 項視覺證據鍵名、6 組 ROI、局數正規化、跨平台字型偵測、QSV/CPU 編碼器探測、`ffprobe` 封裝 |
| `scripts/stage0_vm_proxy.py` | 66 | Stage 0 CLI 入口 | 解析命令列參數，依序串接下載／本地轉檔、訊號抽取與代理分段 |
| `scripts/stage0_prepare_and_proxy.py` | 799 | Stage 0 核心引擎 | YouTube DASH/HLS 備援下載、1s 音訊 Z-score \+ 1fps ROI 動作抽取、靜音區段偵測與橋接、開賽錨點圖與全片半局掃描圖、半局優先 `<=150s` 代理影片建置 |
| `scripts/stage1_visual_zoom_and_frames.py` | 340 | Stage 1 純視覺輔助 | 提供 `coarse-scan`（0.25fps）、`high-fps-track`（2–3fps 10–15s 軌跡追蹤）、`far-field-zoom`（720p/1080p 上半部 2B/3B＋外野放大）三種抽幀格圖工具 |
| `scripts/stage15_validate_and_contact_sheet.py` | 542 | Stage 1.5 驗證與總覽 | 合併 Stage 1 JSON、跨段重疊去重（14s/12s）、得分尾段保護、8 類異常稽核（`pa_audit_report.json`）、產出 Manifest／Markdown 時間軸與 3 格總覽圖（`pa_review_grid.jpg`） |
| `scripts/parse_myscore_pbp.py` | 237 | 官方逐球紀錄解析器 | 決定性解析 `myscore.games/show_text.php` HTML，分離正式打席、附屬得分事件、非打席跑壘事件與全半局交錯時序 |
| `scripts/stage16_official_reconcile.py` | 1,082 | Stage 1.6 對帳引擎 | 執行 16 道硬卡控比對、自動裁切 `<=150s` 12fps 複檢片與 3 種 720p/1080p 放大驗證圖、更新 `pa_audit_report.json` |
| `scripts/stage2a_render_1080p60.py` | 45 | Stage 2A CLI 入口 | 封裝高畫質剪輯參數（原生 FPS 自動偵測、`--max-size-mb 75`、`--workers 2`） |
| `scripts/stage2a_render_highlights.py` | 298 | Stage 2A 高畫質渲染 | 強制執行 Stage 1.6 硬卡控、下載高畫質原片（含 HLS 備援）、燒錄繁中左上角角標、無損串接、超檔自動調整 CRF |
| `scripts/stage2b_slowmo_mechanics.py` | 55 | Stage 2B 慢動作抽取 | 選配模組：針對 `needs_deep_mechanics: true` 的打席抽取 0.25x 無聲慢動作片段 |

---

## 3\. 系統整體架構與資料流

```
flowchart TD
    IN["輸入來源：YouTube URL / 本地影片 (+ 可選官方逐球紀錄 URL)"] --> S0A

    subgraph STAGE0["Stage 0：媒體前置與半局優先分段"]
        S0A["Pass 0A：stage0_vm_proxy.py --scan-only\n下載 360p/480p + 音訊 (含 HLS 備援)\n抽取 1s 音訊 Z-score + 1fps 五區 ROI 動作"]
        S0A --> S0G["產出 opening_anchor_grid.jpg\n與 half_inning_scan/inning_scan_grid_XX.jpg"]
        S0G --> S0H["檢視格圖 → 建立 half_innings.json\n(守備換隊球衣顏色 + 捕手護具)"]
        S0H --> S0B["Pass 0B：--half-innings-json\n不跨半局切分 <=150s、18s 重疊代理片\n產出 proxy_chunks/*.mp4 + proxy_map.json"]
    end

    S0B --> S1
    S0B -.->|"背景同步下載"| HQ["yt-dlp 下載 raw_hq.mp4 (<=1080p H.264)"]

    subgraph STAGE1["Stage 1：波次隔離多模態標記"]
        S1["波次派發 (每次 6–8 個全新 Subagent)\n1 Chunk (<=150s) = 1 Fresh Subagent\n禁用 send_message 重用"]
        S1 --> S1Z["純視覺／外野／多跑者複檢：\nstage1_visual_zoom_and_frames.py\nhigh-fps-track (2.5fps) & far-field-zoom (2fps)"]
        S1Z --> S1J["寫出 stage1_chunk_XX.json"]
    end

    S1J --> S15

    subgraph STAGE15["Stage 1.5：驗證、去重與視覺總覽"]
        S15["stage15_validate_and_contact_sheet.py\n跨段去重 (14s/12s) + 得分尾段保護 + 8 類異常稽核"]
        S15 --> M1["產出 pa_clips_manifest.json\npa_clips_timeline.md\npa_audit_report.json\npa_review_grid.jpg"]
    end

    M1 --> CHECK_OFF{"有官方逐球紀錄？"}
    CHECK_OFF -->|"是"| PBP["parse_myscore_pbp.py\n產出 official_pas.json"]
    PBP --> S16

    subgraph STAGE16["Stage 1.6：16 道硬卡控官方對帳"]
        S16["stage16_official_reconcile.py\n執行 16 道硬卡控檢查"]
        S16 -->|"0 衝突 (unresolved_innings=[])"| PASS16["通過 Stage 1.6 硬卡控"]
        S16 -->|"有衝突半局"| AUDIT["自動切 <=150s 12fps 稽核片\n+ 720p 本壘/丟棄錨點/遠景放大圖\n派發全新 Subagent 覆核修正 Manifest"]
        AUDIT --> S16
    end

    CHECK_OFF -->|"否"| S2A
    PASS16 --> S2A
    HQ --> S2A

    subgraph STAGE2["Stage 2A / 2B：高畫質渲染與零容忍抽檢"]
        S2A["stage2a_render_1080p60.py\n強制檢查 Stage 1.6 硬卡控 (count_mismatch 不可繞過)\n原生 FPS 渲染 + 繁中角標 + 自動 CRF 控檔 (<=75MB)"]
        S2A --> S2Q["零容忍渲染後抽檢：\n中文字型抽幀 + 360p 15fps 複檢合輯"]
        S2A -.->|"選配"| S2B["stage2b_slowmo_mechanics.py\n0.25x 慢動作力學切片"]
    end

    S2Q -->|"全數通過"| S3["Stage 3：Google Drive 歸檔\npirates_baseball/highlights/<game>\n(>6.5MB 自動無損分段 <=6.2MB)"]
    S2Q -->|"發現錯標/漏切"| M1
```

---

## 4\. 核心運行邏輯分階段詳解

### 4.1 共用設定與基礎工具層（`scripts/config.py`）

`config.py` 為全管線的單一事實來源（Single Source of Truth），定義以下常數與工具函式：

- **事件類型對照表（`EVENT_ZH`）**：涵蓋 11 種終結狀態：`hit_single`（一壘安打）、`hit_extra_base`（長打）、`home_run`（全壘打）、`strikeout_swinging`（揮空三振）、`strikeout_looking`（站著三振）、`walk_or_hbp`（保送/觸身）、`out_grounder`（滾地出局）、`out_fly_or_line`（飛球/平飛出局）、`reached_on_error`（失誤上壘）、`sacrifice`（犧牲打），以及專門處理遠景盲區的 `needs_review`（待確認）。  
- **出局集合（`OUT_EVENT_TYPES`）**：包含兩種三振、滾地、飛球/平飛與犧牲打，用於 Stage 1.5 半局出局數完整性檢核。  
- **純視覺打席終結 3 判準（`VALID_PA_END_TRIGGERS`）**：  
  1. `batter_replaced`：打者離場並由不同球員接替打擊（比對背號、體型、左右打）。  
  2. `ran_to_first`：打者棄棒跑向一壘（安打、保送、觸身球或野手選擇）。  
  3. `half_inning_swap`：發生攻守交換（第 3 出局）。  
- **4 項強制客觀視覺證據（`VISUAL_EVIDENCE_KEYS`）**：`fielder_reaction`、`batter_trajectory_past_1b`、`throw_and_umpire_gesture`、`exiting_player_identity`。  
- **6 組標準化 ROI（`DEFAULT_ROIS`）**：  
  - `home_plate: (0.00, 0.35, 0.78, 0.92)`：寬視野本壘區，同時涵蓋一壘側、本壘後方與三壘側固定機位。  
  - `catcher`、`batter`、`pitcher`、`field`：供 Stage 0 細粒度動作分析。  
  - `far_field_upper: (0.00, 0.05, 1.00, 0.58)`：原片上半部（二三壘與外野）放大裁切區。  
- **系統輔助函式**：  
  - `normalize_inning_label()`：將 `TOP 1`、`BOT 3`、`一局下`、`4局上（進攻）` 統一轉換為 `N上` / `N下`。  
  - `detect_font()`：跨 Windows / macOS / Linux 自動搜尋 CJK 字型（VM Linux 優先 `/usr/share/fonts/opentype/noto/NotoSerifCJK-Bold.ttc`）與英數等寬字型，並提供 `escape_drawtext_fontpath()` 與 `escape_drawtext_text()` 供 FFmpeg `drawtext` 安全跳脫。  
  - `resolve_video_encoder()` & `build_video_codec_args()`：自動探測 Intel Quick Sync（`h264_qsv`）硬體編碼，不可用時自動退回 CPU `libx264`（強制 `-threads 1` 以避免多執行緒爭搶 2-vCPU VM 資源）。

---

### 4.2 Stage 0：媒體前置、雙模態預篩與半局優先分段

由 `stage0_vm_proxy.py`（CLI）呼叫 `stage0_prepare_and_proxy.py`（核心實作），負責將數小時原片轉為精準、低幻覺風險的短代理片段：

1. **媒體取得與 403 備援**：  
   - **YouTube 模式（`download_lightweight_proxy`）**：使用 `yt-dlp`（附帶 `--js-runtimes node`、`--retries 10`、`--concurrent-fragments 8`）下載 `<=480p` H.264 影像（`raw_360p.mp4`）與音軌（`raw_audio.m4a`）。若直連 DASH 遭遇 HTTP 403，自動退回 **HLS `m3u8` 串流**（影像 `230/231`，音訊 `234/233` 並轉 AAC 128k）。  
   - **本地影片模式（`prepare_local_proxy`）**：轉檔為 `640:-2` 代理片並抽取音軌；若無音軌則用 `anullsrc` 生成等長靜音軌，後續自動觸發純視覺模式。  
2. **雙模態訊號抽取（`extract_signals` → `stage0_signals.npz`）**：  
   - **音訊流**：以 16kHz 單聲道 PCM 切為 0.1 秒小段算 RMS，每秒取最大 RMS 並以中位數絕對偏差（MAD）計算強健 Z-score（`aud_z`）。  
   - **視覺流**：以 1fps 取灰階高斯模糊影格做相鄰幀絕對差分（`cv2.absdiff`），計算 5 組 ROI 平均動作強度。  
3. **靜音偵測與純視覺自動判定**：  
   - `detect_silent_segments()` 找出連續 `>=15s` 音訊平坦區段（`|aud_z - min_val| < 0.05`）。  
   - 當使用者傳入 `--pure-visual` 或靜音比例 `>= 85%` 時，自動啟用 `pure_visual_mode`。  
4. **高召回候選視窗（`build_candidate_windows`）**：  
   - 複合觸發條件：一般模式採 `aud_z >= 1.2` 或 `home_plate >= P80` 或 `field >= P86` 或 `(home_plate >= P50 & pitcher >= P78)`；純視覺模式忽略音訊並放寬動作門檻（`P75` / `P82` / `P72`）。  
   - 前後各擴張 `pad_before=6s`、`pad_after=6s`；對靜音區段若 `P65(home_plate) >= 0.85 * median` 則整段橋接保留；對超過 `max_drop_gap=12s` 的丟棄縫隙若局部 `P70 >= median` 則在峰值處補回 `[-6s, +8s]`；最後合併間隔 `<=20s`（`merge_gap`）的視窗。  
5. **兩階段半局優先分段（Half-Inning-First Two-Pass）**：  
   - **Pass 0A（`--scan-only`）**：產出前 6 分鐘每 4 秒 1 格的 `opening_anchor_grid.jpg`（標示 `[IN]`/`[DROP]`）與全片低幀率掃描圖 `half_inning_scan/inning_scan_grid_XX.jpg`（預設每 8 秒，純視覺建議 `--inning-scan-step 4` 即 0.25fps），寫出 `stage0_scan_meta.json`。  
   - **Pass 0B（`--half-innings-json half_innings.json`）**：載入人工／主控端判定的各半局起訖時間與攻守球衣顏色，將候選視窗嚴格裁切於各半局區間內（絕不跨半局混切），超過 `max_chunk_sec=150s` 的長半局以 `overlap_sec=18s` 切分，並行渲染 `640x360` 15fps、左上角燒錄黃色 ASCII 標籤（`1T | W001 | HH:MM:SS`）的代理片段並無損串接為 `proxy_chunks/proxy_chunk_XX.mp4`，同時輸出完整時間映射檔 `proxy_map.json`。

---

### 4.3 Stage 1：波次隔離 Subagent 標記與純視覺兩段式追蹤

由主控端依 `SKILL.md` 協定調度，並於需要時搭配 `stage1_visual_zoom_and_frames.py`：

1. **嚴格全新 Subagent 隔離（Fresh Subagent Isolation）**：  
   - 每個 `<=150s` Chunk 強制透過 `invoke_subagent` 啟動 **1 個全新 Subagent**，每波並行 6–8 個，**嚴禁使用 `send_message` 重用**，徹底根除跨段視覺 Token 累積導致的局數錯亂與時間戳幻覺。  
   - **輕量化主控聚合**：每個 Subagent 直接將完整 JSON 寫入 `<work_dir>/stage1_chunk_XX.json`，僅回報 2–3 行摘要（Chunk ID、半局、打席數、`needs_review` 數量），避免長比賽（\>90 分鐘）撐爆主控端上下文。  
   - 同時在背景透過 `yt-dlp` 下載高畫質原片 `raw_hq.mp4`（空間吃緊時可放 `/dev/shm/raw_hq.mp4` 並建立軟連結）。  
2. **純視覺／無計分板 5 步驟判讀協定**：  
   - ① 以守備方換隊球衣顏色＋捕手護具切分半局 → ② 僅憑 `batter_replaced` / `ran_to_first` / `half_inning_swap` 認定打席終結 → ③ 投球前掃描壘包與累計出局數 → ④ 先低幀率定位再 2–3fps 收集 4 項客觀視覺證據（含**撿球棒排雷規則**：絕不可將本壘附近彎腰撿球棒的下一棒或球僮誤認為出局退場打者）→ ⑤ 遠景模糊先裁切放大原片上半部，仍無法確認則標 `review_status: "needs_review"` 並記錄 `blind_spot_clues`，嚴禁硬猜。  
3. **純視覺兩段式抽幀與遠景放大工具（`stage1_visual_zoom_and_frames.py`）**：  
   - `coarse-scan`：以 `0.25 fps`（每 4 秒 1 幀）產出 6x8 格圖，定位攻守交換與最後一球起點。  
   - `high-fps-track`：以 `2.0–3.0 fps`（預設 `2.5 fps`）擷取擊球／進手套後 `10–16s`（預設 `14s`）連續畫面，產出 4x4 格圖追蹤打者過一壘後軌跡與守備反應。  
   - `far-field-zoom`：直接讀取 720p/1080p `raw_hq.mp4`，裁切 `far_field_upper` ROI（`x: 0.00–1.00, y: 0.05–0.58`）以 `2.0–3.0 fps` 產出 3x4 高清格圖，釐清外野落點與二三壘觸殺。

---

### 4.4 Stage 1.5：跨段驗證、異常稽核與 3 格總覽圖

由 `stage15_validate_and_contact_sheet.py` 執行：

1. **事件合併與時間保護**：  
   - 讀取所有 `stage1_chunk_XX.json`（及選配 `--extra-json` 補掃檔），過濾 `is_pa_terminal_event=false` 與 `foul_or_non_terminal`。  
   - 若事件未填局數，自動繼承 `proxy_map.json` 中對應 Chunk 的 `inning_half` 並正規化為 `N上`/`N下`。  
   - **得分尾段保護**：偵測 `has_scoring_play` 或得分關鍵字，若有 `runner_scored_sec` 則確保 `re_sec >= runner_scored_sec`；得分打席最短 12s（預設 13s），一般打席最短 5s（預設 9s），單片段上限 24s，並套用前後緩衝（預設 `pad_before=1.0s`, `pad_after=1.5s`）。  
2. **跨 Chunk 重疊去重**：  
   - 依起始時間排序；若相鄰事件重疊且「來自不同 Chunk 且起點差 `<14.0s`」或「同半局且起點差 `<12.0s`」，視為 15–20s 分段重疊造成的重複事件並保留較完整者；其餘輕微重疊則於中點平分切開。  
3. **8 類自動化異常稽核（`pa_audit_report.json`）**：  
   - `opening_runners_on_base`：首打席（`PA_01`）已出現壘上跑者或打點線索，警示開賽前序漏抓。  
   - `needs_review_blind_spots`：彙整所有標註為 `needs_review` 的盲區打席與所見線索。  
   - `bat_pickup_misidentification_risk`：掃描摘要與退場證據中是否出現「撿球棒退場／球僮出局」等排雷警訊。  
   - `incomplete_visual_evidence`：純視覺模式下檢查是否缺少 `pa_end_trigger` 或任一項 `VISUAL_EVIDENCE_KEYS`。  
   - `suspected_non_pa_baserunning`：揪出僅含盜壘失敗／牽制／暴投得分而無打席終結詞的誤收片段。  
   - `duplicate_same_batter_pa`：同半局相鄰打席共用相同 `batter_enter_sec`（`<=3.0s`）。  
   - `low_out_count` & `inning_jump`：非最末半局出局數 `<3` 或跨段局數跳躍不連續。  
   - `in_inning_dropped_gaps`：半局時間跨度內存在 `>=15s` 的 Stage 0 預篩空白縫隙。  
4. **產出物**：`pa_clips_manifest.json`、`pa_clips_timeline.md`、`pa_audit_report.json`，以及每打席取「開頭 \+1.5s／中點／結尾 \-1.5s」3 格拼接而成的 `pa_review_grid.jpg`（`needs_review` 標示橘色 `REVIEW` 標籤）。

---

### 4.5 Stage 1.6：官方逐球紀錄解析與 16 道硬卡控對帳

當使用者提供官方紀錄時，先由 `parse_myscore_pbp.py` 解析，再由 `stage16_official_reconcile.py` 執行嚴格對帳。

#### 官方解析器（`parse_myscore_pbp.py`）

以決定性正規表示式解析 `myscore.games/show_text.php` HTML，將每行文字分為 4 類結構輸出至 `official_pas.json`：

1. `pas`：正式打席列表（含 `inning_half`、`pa_index_in_inning`、`batter`、`official_result_zh`、`official_summary_zh`、`has_scoring_play`）。  
2. `attached_scoring_events`：緊接於正式打席後、由該打席直接導致的「壘上跑者回本壘得分」，自動附加回前一正式打席並設 `has_scoring_play=true`。  
3. `non_pa_events_by_inning`：盜壘、暴投、捕逸、牽制、夾殺、觸殺出局等獨立非打席事件（絕不計入正式打席數）。  
4. `chronological_events_by_inning`：正式打席（`kind: "pa"`）與非打席事件（`kind: "non_pa"`，含 `after_pa_index` 與 `is_baserunning_out`）的完整交錯時序表。

#### 16 道硬卡控總表（`stage16_official_reconcile.py`）

| \# | 硬卡控代碼（Issue Type） | 檢查邏輯與門檻 | 防呆目的 |
| :---: | :---- | :---- | :---- |
| 1 | `count_mismatch` | 半局偵測打席數 ≠ 官方打席數 | 阻止漏抓或多抓打席（Stage 2A 不可強制跳過） |
| 2 | `semantic_mismatch` | 嚴格比對語意分類（區分 `xbh`、`single`、`error`、`walk_hbp`、`strikeout`、`out_in_play`，僅容許 `single <-> error`） | 避免長打與一安/失誤錯位套標 |
| 3 | `silent_dropped_gap` | 半局內存在與靜音區段重疊且 `>=8s` 的預篩丟棄縫隙 | 防止靜音時段漏抓無聲保送或短打席 |
| 4 | `silent_inning_unverified` | 半局落於 `silent_segments` 且尚未 `audit_verified=true` | 即使未丟棄秒數，靜音區段計分板常延遲，強制純物理動作覆核 |
| 5 | `baserunning_shift_risk` | 官網該半局含盜壘失敗／牽制／觸殺出局且未全數 `audit_verified` | 防止壘間跑壘出局被當成正式打席導致整局級聯錯位 |
| 6 | `missing_audit_evidence` | `audit_verified=true` 但 `audit_evidence` 為空 | 杜絕未看畫面就蓋章放行（Rubber-stamping） |
| 7 | `action_truth_violation` / `evidence_contradiction` | 需揮棒之官方結果卻標 `batter_swung!=true`，或佐證含「未見／同一名打者／球僮／撿球棒退場」等紅旗詞 | 確保畫面實體動作與官方結果一致，防範撿棒誤認與腦補 |
| 8 | `duplicate_same_batter_pa` | 同半局相鄰兩打席 `batter_enter_sec` 差距 `<=3.0s` | 阻止同一打席被強拆為兩筆打席 |
| 9 | `unexplained_inter_pa_gap` | 同半局相鄰打席間隔 `>120s` 且無 `non_pa_event_anchors` 或換投/長打席說明 | 揪出中間漏抓的靜音保送或短打席 |
| 10 | `missing_scoring_timestamp` | 官方 `has_scoring_play=true` 且已驗證，但缺少落在 `[clip_start, clip_end+0.5]` 內的 `runner_scored_sec` | 確保得分打席對準正確槽位且未截斷跑者回本壘 |
| 11 | `non_pa_order_violation` | 含跑壘出局的半局須於 `non_pa_event_anchors[inn]` 填報起訖秒數，且嚴格滿足 `prev_PA.end - 2s <= anchor.start` 與 `anchor.end <= next_PA.start + 2s` | 用時間夾擠數學保證非打席跑壘事件與前後打席不錯位 |
| 12 | `clip_duration_exceeded` | 非得分片段 `>20s` 或得分片段 `>26s` | 防止把整段多球打席混入單一終結球片段 |
| 13 | `swing_flip_requires_zoom` / `unanchored_swing_requires_zoom` | 將 Stage 1 的 `batter_swung=false` 翻轉為 `true`，或填入不在 Stage 1 揮棒錨點 `±8s` 內的新時間點，且未經 `zoom_verified=true` | 強制透過 720p 中段 12 格放大圖確認實體揮棒 |
| 14 | `dropped_stage1_swing_anchor` | Stage 1 原先偵測到的 `batter_swung=true` 錨點在半局範圍內被遺漏且未記載於 `dropped_stage1_anchors_explained[inn]` | 禁止在對帳過程中靜默丟棄 Stage 1 實體揮棒錨點 |
| 15 | `dropped_anchor_requires_zoom` | 欲剔除 Stage 1 揮棒錨點時，原因含撿棒/同打者紅旗詞，或未同時滿足 `zoom_verified=true` 與 `batter_ran_to_first=false` | 防止同側打者撿棒錯覺誤刪真實安打/擊球打席 |
| 16 | `scoring_slot_shift` | 靜音或含跑壘出局半局須明確填報布林值 `runner_crossed_home_plate`，且必須完全等於官方 `has_scoring_play` | 雙向核對得分槽位，杜絕把得分跑者硬凹成球僮 |

#### 自動複檢素材產出（`--cut-audit-clips`）

針對每個衝突半局，腳本自動產出以下素材供 **全新 Stage 1.6 Subagent（每隻最多處理 1–2 個衝突半局）** 覆核：

- `official_audit_clips/audit_<inn>_partX.mp4`：`<=150s`（15s 重疊）、`640x360` 12fps 燒錄黃色時間戳的完整連續稽核片。  
- `zoom_<inn>_<pa_id>.jpg`：720p/1080p 本壘區 12 格（0.5s 間隔）中段放大圖。  
- `zoom_drop_<inn>_<sec>s.jpg`：720p/1080p 寬內野＋本壘＋待機區 12 格（1.0s 間隔）丟棄錨點放大圖。  
- `farfield_<inn>_<pa_id>_p1.jpg` / `_p2.jpg`：針對外野球、壘上有人、得分或 `needs_review` 打席產出 2.0fps 上半部遠景 12 秒（兩張 3x4）放大圖。  
- 每次執行後自動重新呼叫 `_audit_and_report()` 同步更新 `pa_audit_report.json`。

---

### 4.6 Stage 2A / 2B：硬卡控高畫質渲染、自動 CRF 控檔與慢動作抽取

1. **Stage 2A 硬卡控守門（`verify_official_audit_gate`）**：  
   - 若存在 `official_conflict_report.json`，檢查 `unresolved_innings`、`count_mismatch` 與總打席數一致度。  
   - **不可繞過條款**：只要有 `count_mismatch` 或總打席數不符，即使傳入 `--force-skip-audit` 仍強制拋出 `RuntimeError` 中斷渲染。  
2. **高畫質單段渲染與繁體中文角標（`render_highlights`）**：  
   - 預設 `--fps 0` 自動探測來源原生 FPS（上限 60fps），避免 30fps 來源無謂倍幀膨脹體積。  
   - 左上角 `drawtext` 半透明黑底白字角標格式：`#PA_XX | 局數 | 結果 | 原片時間`；若 `review_status == "needs_review"`，強制顯示 `待確認` 或 `結果(待確認)`。  
   - 並行渲染至 `<work_dir>/clips_hq/PA_XX.mp4`（VM 建議 `--workers 2`，單進程 `-threads 1`），再以 FFmpeg `concat` `-c copy -movflags +faststart` 無損合併為最終 MP4。  
3. **自動 CRF 檔案大小控制（`--max-size-mb 75`）**：  
   - 若合併後檔案超過上限，依 `6.0 * log2(orig_mb / max_size_mb) + 1.0` 估算 CRF 升幅，依序嘗試最多 3 階（上限 CRF 32，音訊 `-c:a copy`）重編至低於目標體積。  
4. **渲染後零容忍抽檢（`SKILL.md` 規定，阻擋 Stage 3 上傳）**：  
   - 抽取第 3 秒影格確認繁中字型無亂碼；針對衝突、靜音、位移 `>3s` 或 `needs_review` 片段組裝 `<=3 分鐘` 的 `640x360` 15fps 複檢合輯直接目視確認，若發現暴投誤標、局間熱身混入、打者錯位或得分截斷，立即中止上傳並回頭修正 Manifest。  
5. **Stage 2B 慢動作力學抽取（`stage2b_slowmo_mechanics.py`）**：  
   - 讀取 `pa_clips_manifest.json` 中 `needs_deep_mechanics: true` 的打席（上限 10 支，每段最長擷取原片 8s），透過 `setpts=4.0*PTS`（0.25x 無聲）輸出至 `out_dir/slowmo_mechanics/PA_XX_slowmo.mp4`。

---

### 4.7 Stage 3：Google Drive 歸檔與大檔無損分段備援

通過 Stage 2A 零容忍抽檢後，將成果歸檔至 Google Drive `pirates_baseball/highlights/<YYYYMMDD>_<game_name>`：

- **小檔直傳（`<=6.5 MB`）**：直接透過 `file://` URI 上傳完整 MP4。  
- **大檔無損分段備援（`>6.5 MB`）**：建立 `mp4_segments/` 子資料夾，將 `<work_dir>/clips_hq/PA_XX.mp4` 依序以 FFmpeg `-f concat -c copy` 無損分組為每段 `<=6.2 MB` 的連續 MP4 上傳，並附上 `concat_list.txt` 供本地無損合併；同時保留完整單一 MP4 透過 `google:show_file` 提供即時下載。  
- 同步上傳伴隨檔案：`pa_clips_timeline.md`、`pa_clips_manifest.json`、`pa_audit_report.json`、`pa_review_grid.jpg`。

---

## 5\. 關鍵資料契約（Core JSON Schemas）

### 5.1 `half_innings.json`（Stage 0 Pass 0B 輸入）

```json
[
  {
    "inning_half": "1上",
    "start_sec": 0,
    "end_sec": 320,
    "offense_jersey": "白衣藍字",
    "defense_jersey": "紅衣"
  }
]
```

### 5.2 `proxy_map.json`（Stage 0 輸出 → Stage 1 / 1.5 / 1.6 共用）

- 頂層欄位：`source`、`raw_duration_sec`、`pure_visual_mode`、`chunk_mode`（`half_inning_first` 或 `time_capped_150s`）、`max_chunk_sec`、`overlap_sec`、`silent_segments`、`half_inning_scan_grids`、`chunks`。  
- 每個 Chunk 包含：`chunk_id`、`file`、`proxy_duration_sec`、`raw_start`、`raw_end`、`inning_half`、`part_index`、`part_total`、`offense_jersey`、`defense_jersey`、`windows`（`proxy_start/end` ↔ `raw_start/end` 映射）。

### 5.3 `pa_clips_manifest.json`（核心單一真相清單）

每筆 `clips[]` 紀錄包含時間與結果（`pa_id`, `clip_start_sec`, `clip_end_sec`, `event_type`, `event_type_zh`, `inning_half_guess`, `summary_zh`）、純視覺證據（`pa_end_trigger`, `batter_profile`, `batter_enter_sec`, `batter_swung`, `pre_pitch_bases`, `pre_pitch_outs`, `post_play_outs`, `visual_evidence.{fielder_reaction, batter_trajectory_past_1b, throw_and_umpire_gesture, exiting_player_identity}`, `review_status`, `blind_spot_clues`）、得分與對帳欄位（`has_scoring_play`, `runner_scored_sec`, `runner_crossed_home_plate`, `audit_verified`, `audit_evidence`, `zoom_verified`）。頂層可附加 `non_pa_event_anchors` 與 `dropped_stage1_anchors_explained` 供 Stage 1.6 驗證。

---

## 6\. VM 環境實務要點與防雷設計（Gotchas）

1. **磁碟空間分配**：執行前先檢查 `df -h /working_dir /tmp /dev/shm`；若 `/working_dir` 剩餘空間 `<1 GB`，應將大型中繼檔（`raw_360p.mp4`、`proxy_chunks/`、`clips_hq/`）放於 `/tmp/baseball_pa_<game_id>/`（高畫質原片可放 `/dev/shm/raw_hq.mp4` 並建軟連結），僅將最終交付物寫入 `artifacts/file_generation/ttl=63d/output/`。  
2. **2-vCPU 並行節流**：FFmpeg 渲染維持 `--workers 2` 且 `libx264` 固定 `-threads 1`，避免高負載導致逾時或 OOM。  
3. **防幻覺鐵律**：25 分鐘以上比賽一律採用兩階段半局優先分段（`<=150s`、`18s` 重疊），Stage 1 與 Stage 1.6 全面禁止重用 Subagent。  
4. **網路與 SSL 穩定性**：`yt-dlp` 固定附加 `--no-check-certificates --js-runtimes node --retries 10 --fragment-retries 10 --concurrent-fragments 8`，並在 HTTP 403 時自動切換 HLS `m3u8`。  
5. **Drive 單檔二進位上限**：二進位媒體檔案受 `<=6.5 MB` 單檔限制，大檔一律透過 `mp4_segments/` 無損分段上傳。