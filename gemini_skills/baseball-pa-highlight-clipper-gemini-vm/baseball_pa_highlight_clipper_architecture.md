# `baseball-pa-highlight-clipper-gemini-vm` 程式架構與運行邏輯文件

## 1. 專案概覽與設計目標

`baseball-pa-highlight-clipper-gemini-vm` 是一套專為 **Gemini VM 沙盒環境**設計的棒球全場比賽「每打席最終結果（Terminal Plate Appearance, PA）」自動化精華剪輯管線。

### 核心設計目標

1. **免外部 API Key 的混合架構**：在本地 VM 以 Python + FFmpeg + OpenCV + `yt-dlp` 完成音訊/視覺預篩、代理分段與高畫質渲染，將多模態判讀直接交由原生 VM Subagent（`view_file`）處理。
2. **Google Drive 優先查源與多段比賽無漂移自動合併**：支援在 YouTube 下載前優先比對 Google Drive 兩處快取資料夾（`yt_daily_job/cloud_sync_upload` → `pirates_baseball/videos`），並支援 2 支以上 YouTube URL 或本地影片自動無漂移合併（`source_merge_map.json` / `hq_merge_map.json`）。
3. **支援純視覺／無音訊／無計分板固定機位比賽**：內建純視覺模式（`pure_visual_mode`）、兩段式抽幀追蹤（`0.25 fps` 粗掃 → `2–3 fps` 高幀率追蹤）、720p/1080p 上半部遠景放大（`far_field_upper` ROI），以及強制四項客觀視覺證據清單與「待確認（`needs_review`）」盲區標註機制。
4. **防止長片視覺幻覺與時間飄移**：採用「**半局優先語意分段（Half-Inning-First）**」（含音訊＋計分板＋官方紀錄支援 `<=210s` 上限，純視覺／無音訊／無計分板／無官方紀錄維持 `<=150s` 上限，皆採 `18s` 重疊），搭配「**Stage 1 / Stage 1.6 嚴格全新 Subagent 隔離（Fresh Subagent Isolation，全面禁用 `send_message` 重用，`waves of 4`）**」與「**固定單一主模型紀律**」（避免 prompt cache invalidation）。
5. **官方逐球紀錄 16 道硬卡控對帳與核准局部放行**：若提供 `myscore.games` 等官方逐球紀錄，透過決定性解析器與 16 道硬卡控（Hard Gates）自動揪出漏抓、錯位、跑壘出局誤收、得分截斷與同側打者撿棒誤判，未通過前阻擋高畫質渲染；僅於明確核准來源截斷／黑屏時開放 `--allow-partial` 局部放行並嚴格驗算預期打席數。
6. **視覺無損單次編碼與流一致性硬卡控**：Stage 2A 預設採原生 FPS 自動偵測、`CRF 17`、`preset=fast`、2 秒固定關鍵幀（`-g`/`-keyint_min`/`-sc_threshold 0`）、統一 `44100 Hz / 2ch / 128k AAC` 音訊，並預設停用 75 MB 自動二次壓縮（`--max-size-mb 0`）。Stage 2A 與 Stage 3 均強制執行 `verify_stream_uniformity()` 硬卡控，阻擋混雜音訊取樣率或異構視訊流進入 `-c copy` 合併或分段。
7. **雲端硬碟自動歸檔與大檔無損分段備援**：成片超過 `6.5 MB` 時透過 `stage3_lossless_segment.py` 以 FFmpeg `-c copy` 無損分組為 `<=6.2 MB` 區段（超大單一打席亦自動於 2 秒關鍵幀邊界無損切分為 `PAXXa.mp4`、`PAXXb.mp4`），附上 `concat_list.txt` 與 `segments_manifest.json`，並採 5–8 檔並行批次上傳至 Google Drive。

---

## 2. 專案目錄結構、模組總覽與依賴關係

本技能目錄共含 **14 個核心專案檔案**（`SKILL.md` + 13 支 Python 模組，合計 **5,462 行**；另附本架構文件共 15 個追蹤檔案）：

| 檔案路徑 | 行數 | 角色定位 | 內部依賴（local imports） | 核心職責 |
| :--- | ---: | :--- | :--- | :--- |
| `SKILL.md` | 217 | 流程編排規格書 | — | 定義 Stage 0–3 完整作業流程、純視覺 5 步驟 Subagent 提示詞模板、Google Drive 優先查源、波次隔離與 Drive 歸檔協定 |
| `scripts/config.py` | 693 | 共用設定與工具庫（函式庫） | — | 多 URL 解析與無漂移合併、11 種打席事件中文標籤、統一角標解析、純視覺終結判準、4 項視覺證據鍵名、6 組 ROI、局數正規化、字型偵測、編碼器/固定 GOP 與標準化 AAC 參數、`verify_stream_uniformity()`、`ffprobe` 封裝 |
| `scripts/download_drive_source.py` | 110 | Google Drive 查源下載（CLI） | `config` | 依 `--file-id` 由 `drive.usercontent.google.com` 下載 `>10 MB` 比賽影片，驗證視訊流；若遇私人檔案導向登入頁則以 exit code `2` 回報 `DRIVE_AUTH_REQUIRED` |
| `scripts/download_hq_source.py` | 89 | Stage 1 高畫質準備（CLI） | `config`, `stage2a_render_highlights` | 循序下載單段或多段 `<=1080p` YouTube 原片（含 HLS 備援），或接受多段本地 Drive 影片自動合併為 `raw_hq.mp4`（產出 `hq_merge_map.json`） |
| `scripts/parse_myscore_pbp.py` | 237 | 官方逐球紀錄解析器（CLI） | `config` | 決定性解析 `myscore.games/show_text.php` HTML，分離正式打席、附屬得分事件、非打席跑壘事件與全半局交錯時序 |
| `scripts/stage0_vm_proxy.py` | 125 | Stage 0 入口（CLI） | `config`, `stage0_prepare_and_proxy` | 解析命令列參數（支援多 URL / 多本地檔、`--step {all,proxy,audio,scan}`、`--scan-only`、`--half-innings-json`），串接代理準備、訊號抽取與分段 |
| `scripts/stage0_prepare_and_proxy.py` | 1030 | Stage 0 核心引擎（函式庫） | `config` | YouTube DASH/HLS 備援下載與多段合併、本地 15fps `-threads 2` `.part` 原子轉檔、AAC 無損 `-vn -c:a copy` 快速通道、1s 音訊 Z-score + 1fps 五區 ROI 動作、靜音偵測與橋接、開賽錨點圖與全片半局掃描圖、半局優先短代理分段建置 |
| `scripts/stage1_visual_zoom_and_frames.py` | 340 | Stage 1 純視覺輔助（CLI） | `config` | 提供 `coarse-scan`（`0.25 fps`）、`high-fps-track`（`2–3 fps` 10–16s 軌跡追蹤）、`far-field-zoom`（720p/1080p 上半部 2B/3B＋外野放大）三種抽幀格圖工具 |
| `scripts/stage15_validate_and_contact_sheet.py` | 565 | Stage 1.5 驗證與總覽（CLI） | `config` | 合併 Stage 1 JSON、`raw_end_sec` 視窗邊界鉗制、超長打席「保尾砍頭」（保留 `stage1_raw_start_sec`）、跨段重疊去重（14s/12s）、得分尾段保護、8 類異常稽核、產出 Manifest／Markdown 時間軸與 3 格總覽圖 |
| `scripts/stage16_official_reconcile.py` | 1192 | Stage 1.6 對帳引擎（CLI） | `config`, `stage15_validate_and_contact_sheet` | 執行 16 道硬卡控比對（支援 `--allow-partial` 核准局部放行與 `stage1_raw_start_sec` 防偽造錨點驗證）、自動裁切 `<=150s` 12fps 複檢片與 3 種 720p/1080p 放大驗證圖、自動刷新 `pa_audit_report.json` |
| `scripts/stage2a_render_1080p60.py` | 53 | Stage 2A 入口（CLI） | `stage2a_render_highlights` | 封裝高畫質渲染參數（預設 `--fps 0`、`--crf 17`、`--preset fast`、`--keyframe-sec 2.0`、`--max-size-mb 0`、`--workers 2`、`--only-pas`、`--auto-normalize-audio`） |
| `scripts/stage2a_render_highlights.py` | 404 | Stage 2A 高畫質渲染（函式庫） | `config` | 強制 Stage 1.6 硬卡控（含 `allow_partial` 預期數計算）、下載高畫質原片（含多 URL 合併與 HLS 備援）、統一繁中角標、流一致性硬卡控、無損 `-c copy` 串接、選配自動 CRF 控檔 |
| `scripts/stage2b_slowmo_mechanics.py` | 82 | Stage 2B 慢動作抽取（CLI + 函式庫） | `config` | 選配模組：針對 `needs_deep_mechanics: true` 的打席抽取 0.25x 無聲慢動作片段（支援 CLI 獨立呼叫） |
| `scripts/stage3_lossless_segment.py` | 325 | Stage 3 無損分段封裝（CLI） | `config` | 強制 `verify_stream_uniformity()` 硬卡控，將 `clips_hq/PA_XX.mp4` 無損分組或以關鍵幀無損切分為 `<=6.2 MB` 可直播 MP4，並輸出 `concat_list.txt` 與 `segments_manifest.json` |
| **核心合計（14 檔）** | **5,462** | **1 份規格書 + 13 支模組** | — | — |

---

## 3. 系統整體架構與資料流

```mermaid
flowchart TD
    IN["輸入來源：1+ YouTube URL / 本地影片 (+ 可選 myscore.games 官方逐球紀錄)"] --> PBP_PRE

    PBP_PRE{"有官方逐球紀錄？"} -->|"是"| PBP["前置：parse_myscore_pbp.py\n產出 official_pas.json (確認半局與打席數)"]
    PBP_PRE -->|"否"| SRC_LOOKUP
    PBP --> SRC_LOOKUP

    SRC_LOOKUP{"YouTube URL 先查\nGoogle Drive 快取？"} -->|"命中 >10MB"| DRV_DL["download_drive_source.py\n(exit 2 = DRIVE_AUTH_REQUIRED 詢問使用者\n其他失敗自動回退 YouTube)"]
    SRC_LOOKUP -->|"命中 <=10MB"| DRV_MCP["drive:download_file_content\n暫存至 work_dir/raw_hq.mp4"]
    SRC_LOOKUP -->|"未命中 / 本地檔"| YT_PATH["YouTube yt-dlp / 本地輸入"]

    DRV_DL --> S0A
    DRV_MCP --> S0A
    YT_PATH --> S0A

    subgraph STAGE0["Stage 0：媒體前置與半局優先分段"]
        S0A["Pass 0A：stage0_vm_proxy.py\n長本地片拆 --step proxy / audio / scan --scan-only\nYouTube 單/多 URL 自動合併 (source_merge_map.json)\n抽取 1s 音訊 Z-score + 1fps 五區 ROI 動作"]
        S0A --> S0G["產出 opening_anchor_grid.jpg\n與 half_inning_scan/inning_scan_grid_XX.jpg"]
        S0G --> S0H["檢視格圖 → 建立 half_innings.json\n(守備換隊球衣顏色 + 捕手護具 / 參考 official_pas.json)"]
        S0H --> S0B["Pass 0B：--half-innings-json\n動態上限 (210s 音訊+計分板+官網 / 150s 純視覺)\n18s 重疊、絕不跨半局切分\n產出 proxy_chunks/*.mp4 + proxy_map.json"]
    end

    S0B --> S1
    S0B --> HQ_CHK{"raw_hq.mp4 已就緒？"}
    HQ_CHK -->|"否（YouTube 回退）"| HQ["循序獨立執行 download_hq_source.py\n輸出 /tmp/baseball_pa_id/raw_hq.mp4\n(多段自動合併 hq_merge_map.json)"]
    HQ_CHK -->|"是（Drive 已暫存）"| S2A_READY["沿用 raw_hq.mp4"]

    subgraph STAGE1["Stage 1：波次隔離多模態標記"]
        S1["波次派發 (waves of 4，固定單一主模型)\n1 Chunk = 1 Fresh Subagent，禁用 send_message 重用"]
        S1 --> S1Z["純視覺／外野／多跑者複檢：\nstage1_visual_zoom_and_frames.py\nhigh-fps-track (2.5fps) & far-field-zoom (2fps)"]
        S1Z --> S1J["寫出 stage1_chunk_XX.json"]
    end

    S1J --> S15

    subgraph STAGE15["Stage 1.5：驗證、鉗制、去重與視覺總覽"]
        S15["stage15_validate_and_contact_sheet.py\n視窗邊界鉗制 (win_end+12s) + 保尾砍頭 (19.5s/25.5s)\n跨段去重 (14s/12s) + 得分尾段保護 + 8 類異常稽核"]
        S15 --> M1["產出 pa_clips_manifest.json\npa_clips_timeline.md\npa_audit_report.json\npa_review_grid.jpg"]
    end

    M1 --> CHECK_OFF{"有官方逐球紀錄？"}
    CHECK_OFF -->|"是"| S16
    CHECK_OFF -->|"否"| S2A

    subgraph STAGE16["Stage 1.6：16 道硬卡控官方對帳"]
        S16["stage16_official_reconcile.py\n執行 16 道硬卡控 (+ 可選 --allow-partial)\n驗證 stage1_raw_start_sec 防偽造錨點"]
        S16 -->|"0 衝突 (unresolved_innings=[])"| PASS16["通過 Stage 1.6 硬卡控"]
        S16 -->|"有衝突半局"| AUDIT["自動切 <=150s 12fps 稽核片\n+ 720p 本壘/丟棄錨點/遠景放大圖\n派發全新 Subagent 覆核修正 Manifest"]
        AUDIT --> S16
    end

    PASS16 --> S2A
    HQ --> S2A
    S2A_READY --> S2A

    subgraph STAGE2["Stage 2A / 2B：視覺無損渲染與零容忍抽檢"]
        S2A["stage2a_render_1080p60.py\nStage 1.6 硬卡控 (count_mismatch 不可繞過)\n原生 FPS + CRF 17 + preset=fast + 2s GOP\n統一 44.1kHz/2ch AAC + --max-size-mb 0\nverify_stream_uniformity() + -c copy 合併"]
        S2A --> S2Q["零容忍渲染後抽檢：\n中文字型抽幀 + 360p 15fps 複檢合輯\n(局部重渲一律走 --only-pas)"]
        S2A -.->|"選配"| S2B["stage2b_slowmo_mechanics.py\n0.25x 慢動作力學切片 (支援 CLI)"]
    end

    S2Q -->|"全數通過"| S3_CHK{"成片 > 6.5 MB？"}
    S2Q -->|"發現錯標/漏切"| M1
    S3_CHK -->|"否"| S3_UP["Stage 3：直傳 Google Drive\npirates_baseball/highlights/<folder_prefix>"]
    S3_CHK -->|"是"| S3_SEG["stage3_lossless_segment.py\nverify_stream_uniformity() + -c copy 分組 <=6.2MB\n超大單 PA 關鍵幀切分 PAXXa/b.mp4\n產出 concat_list.txt + segments_manifest.json"]
    S3_SEG --> S3_BATCH["5–8 檔並行批次上傳至\nmp4_segments/ + 4 份伴隨檔"]
```

---

## 4. 核心運行邏輯分階段詳解

### 4.1 共用設定與基礎工具層（`scripts/config.py`）

`config.py` 為全管線的單一事實來源（Single Source of Truth），提供以下常數、編解碼規格與共用工具：

- **多段來源解析與無漂移合併**：
  - `parse_youtube_urls()`：解析逗號／換行／分號／直線／空白分隔或序列形式的 1 支以上 YouTube URL，維持播放順序並去除完全重複項。
  - `extract_youtube_video_id()`：支援 `watch?v=`、`youtu.be/`、`live/`、`shorts/`、`embed/` 與裸 11 碼 ID。
  - `normalize_and_concat_media()`：當比賽分散於多段影片時，若視訊編碼／解析度／像素格式／FPS 完全一致則走無損 `-c copy` 快速通道；否則統一正規化至最大解析度（上限 `1920x1080`、偶數寬高、15–60fps、`CRF 17`、`preset=fast`、2s GOP）後串接。音訊則對每段以 `apad` + `-t <exact_video_dur>`（無音軌時補 `anullsrc`）精準對齊視訊長度並轉為標準 `44100 Hz / 2ch / 128k AAC`，杜絕 Part 2 之後的影音飄移。
- **事件類型、純視覺判準與 ROI**：
  - `EVENT_ZH`（11 種）：`hit_single`、`hit_extra_base`、`home_run`、`strikeout_swinging`、`strikeout_looking`、`walk_or_hbp`、`out_grounder`、`out_fly_or_line`、`reached_on_error`、`sacrifice` 與 `needs_review`（`待確認`）。
  - `OUT_EVENT_TYPES`：兩種三振、滾地、飛球/平飛與犧牲打。
  - `VALID_PA_END_TRIGGERS`：`batter_replaced`、`ran_to_first`、`half_inning_swap`。
  - `VISUAL_EVIDENCE_KEYS`：`fielder_reaction`、`batter_trajectory_past_1b`、`throw_and_umpire_gesture`、`exiting_player_identity`。
  - `DEFAULT_ROIS`（6 組）：`home_plate (0.00, 0.35, 0.78, 0.92)`、`catcher`、`batter`、`pitcher`、`field`、`far_field_upper (0.00, 0.05, 1.00, 0.58)`。
- **角標、編碼參數與流一致性硬卡控**：
  - `resolve_clip_badge_label()`：依 `official_event_zh` → `event_label_zh` → `event_type_zh` → `EVENT_ZH[event_type]` 優先序解析繁中角標；若 `review_status == "needs_review"` 或 `event_type == "needs_review"`，回傳 `待確認` 或 `<結果>(待確認)`。
  - `build_video_codec_args()`：預設 `quality=17, preset="fast"`，支援 `gop_size` 設定固定關鍵幀（`libx264` 附加 `-g <N> -keyint_min <N> -sc_threshold 0 -threads 1`；`h264_qsv` 附加 `-g <N>`）。
  - `build_audio_codec_args()`：固定輸出 `aac`、`44100 Hz`、`2ch`、`128k`（`DEFAULT_AUDIO_SAMPLE_RATE = 44100`、`DEFAULT_AUDIO_CHANNELS = 2`、`DEFAULT_AUDIO_BITRATE = "128k"`）。
  - `verify_stream_uniformity()`：於 Stage 2A `-c copy` 串接與 Stage 3 無損分段前檢查所有片段的視訊（codec、寬高、`pix_fmt`、`r_frame_rate`）與音訊（codec、`sample_rate`、`channels`）簽章是否完全一致；視訊不一致直接拋出 `RuntimeError` 中斷；僅音訊不一致時，預設阻擋，唯有傳入 `auto_normalize_audio=True` 時才以 `-c:v copy` 原地無損視訊並重編標準化 AAC。
- **系統與文字工具**：`normalize_inning_label()`（統一轉為 `N上` / `N下`）、`hms()` / `parse_hms()`、`detect_font()`、`escape_drawtext_fontpath()`、`escape_drawtext_text()`、`probe_qsv_available()`、`resolve_video_encoder()`、`probe_media()`、`get_duration_sec()`、`has_audio_stream()`。

---

### 4.2 來源取得與 Stage 0：Google Drive 優先查源、預篩與半局優先分段

由 `download_drive_source.py`、`stage0_vm_proxy.py`（CLI）與 `stage0_prepare_and_proxy.py`（核心引擎）協作：

1. **Google Drive 優先查源與 `download_drive_source.py`**：
   - 當輸入為 YouTube URL（尚未提供本地檔）時，先提取 11 碼 `yt_video_id`，依序搜尋 Google Drive `yt_daily_job/cloud_sync_upload`（ID `1Sdy8nOk1E68NIZV7TYw2sRRtLWiIuvYJ`）與 `pirates_baseball/videos`（ID `1BxDk5CmSlxeZVWtYANZ1RhOYv_BxnX5T`）。
   - 命中檔案 `<=10 MB` 時透過 `drive:download_file_content` 下載；`>10 MB` 時獨立呼叫 `download_drive_source.py --file-id <id> --out /tmp/baseball_pa_<game_id>/raw_hq.mp4` 經由 `drive.usercontent.google.com` 下載，並以 `ffprobe` 驗證視訊流完整性（支援 `.part` 原子改名與既有有效檔案重用）。
   - 若遭遇登入重導向或 HTML 頁面（私人檔案），回傳 exit code **`2`** 並輸出 `DRIVE_AUTH_REQUIRED`（嚴禁私自修改權限，必須詢問使用者）；若遇其他網路錯誤或政策攔截，自動回退至 YouTube `yt-dlp` 下載路徑。
2. **多段輸入與 `--step` 三步拆分（`stage0_vm_proxy.py`）**：
   - 同時支援 `--url`（單或多支 YouTube URL，可逗號或空白分隔）與 `--input`（單或多支本地影片）。超過 1 段時自動合併為連續 `raw_360p.mp4` + 時長對齊 `raw_audio.m4a`，並寫出 `source_merge_map.json`。
   - 提供 `--step {all,proxy,audio,scan}`：對於 `>=60 分鐘` 或 `>=1 GB` 的本地／Drive 1080p 影片，可將 Pass 0A 拆為 `proxy` → `audio` → `scan --scan-only` 三條獨立單行指令，避免超過 10 分鐘 VM 指令上限。
   - **YouTube 下載與 403 備援（`download_lightweight_proxy`）**：`yt-dlp` 附加 `--js-runtimes node --retries 10 --fragment-retries 10 --concurrent-fragments 8` 下載 `<=480p` H.264 與音軌；DASH 遇 HTTP 403 自動退回 **HLS `m3u8`**（影像 `230/231`、音訊 `234/233` 並轉 AAC 128k）。
   - **本地轉檔與無損音軌複製（`prepare_local_proxy`）**：以 `scale=640:-2`、`15 fps`、`libx264 -preset ultrafast -crf 28 -threads 2` 搭配 `.part` 原子改名產出 `raw_360p.mp4`；音軌若原本即為 AAC，優先採 **`-vn -c:a copy`** 無損快速抽取，僅在非 AAC 或複製失敗時退回 AAC 128k 重編；無音軌則補等長 `anullsrc` 靜音軌。
3. **雙模態訊號抽取、靜音偵測與候選視窗**：
   - `extract_signals()` 抽取 16kHz 單聲道每秒最大 RMS 強健 Z-score（`aud_z`）與 1fps 灰階高斯模糊影格差分的 5 組 ROI 動作強度，存為 `stage0_signals.npz`。
   - `detect_silent_segments()` 找出連續 `>=15s` 的音訊平坦區段；傳入 `--pure-visual` 或靜音佔比 `>=85%` 時自動啟用 `pure_visual_mode`。
   - `build_candidate_windows()` 以高召回複合門檻（一般模式 `P80/P86/P78`，純視覺忽略音訊改採 `P75/P82/P72`）、`pad_before=6s`/`pad_after=6s`、靜音區段橋接、丟棄縫隙峰值補回（`max_drop_gap=12s`）與 `merge_gap=20s` 建立候選視窗。
4. **兩階段半局優先分段（Half-Inning-First Two-Pass）**：
   - **Pass 0A（`--scan-only`）**：輸出前 6 分鐘 4s 間隔的 `opening_anchor_grid.jpg` 與全片低幀率 `half_inning_scan/inning_scan_grid_XX.jpg`（預設 8s，純視覺建議 `--inning-scan-step 4`），寫出 `stage0_scan_meta.json`。
   - **Pass 0B（`--half-innings-json half_innings.json`）**：嚴格在半局邊界內切分（絕不跨半局混切），動態決定 `--max-chunk-sec`（含音訊＋計分板＋官方紀錄用 **`210s`**，減少約 35%–40% Subagent 數；純視覺／無音訊／無計分板／無官方紀錄維持 **`150s`**），固定 `--overlap-sec 18`，並行渲染 `640x360` 15fps、左上角燒錄黃色 ASCII 標籤（`1T | W001 | HH:MM:SS`）的代理片並輸出 `proxy_map.json`。

---

### 4.3 Stage 1：波次隔離標記、高畫質準備與純視覺兩段式追蹤

1. **嚴格全新 Subagent 隔離、波次節流與單一主模型紀律**：
   - 每個 Chunk 透過 `invoke_subagent` 啟動 **1 個全新 Subagent**，每波並行 **`waves of 4`**（Google AI Pro 預設），等待整波完成再派下一波；**全面禁止使用 `send_message` 重用**。
   - 全程鎖定**單一固定主模型**，禁止中途切換模型，以免引發長上下文 prompt cache invalidation 造成額度暴增。
   - **輕量化主控聚合**：每個 Subagent 直接將結果寫入 `<work_dir>/stage1_chunk_XX.json`，僅回報 2–3 行摘要。
2. **高畫質原片循序準備（`scripts/download_hq_source.py`）**：
   - 若 Stage 0 已由 Google Drive 暫存 `<work_dir>/raw_hq.mp4`（單檔）則直接跳過下載。
   - 若為 YouTube 回退來源，於 Stage 1 獨立單行循序執行 `download_hq_source.py --url "<URL1,URL2>" --work-dir <work_dir> --out <work_dir>/raw_hq.mp4 --no-check-cert`（支援 HLS 備援與多段自動合併寫出 `hq_merge_map.json`），**必須等待完成才可執行下一條 VM 指令**。
   - 若為多段本地 Drive 檔案，可透過 `download_hq_source.py --input <p1> <p2> ...` 合併。
3. **純視覺兩段式抽幀與遠景放大工具（`scripts/stage1_visual_zoom_and_frames.py`）**：
   - `coarse-scan`：`0.25 fps`（每 4 秒 1 幀）6x8 格圖，定位攻守交換與最後一球起點。
   - `high-fps-track`：`2.0–3.0 fps`（預設 `2.5 fps`）擷取 `10–16s`（預設 `14s`）4x4 格圖，追蹤打者過一壘軌跡、野手反應、裁判手勢與退場球員身分。
   - `far-field-zoom`：直接讀取 720p/1080p `raw_hq.mp4`，裁切 `far_field_upper` ROI（`0.00, 0.05, 1.00, 0.58`）以 `2.0–3.0 fps` 產出 3x4 高清格圖，確認外野落點與二三壘觸殺。

---

### 4.4 Stage 1.5：跨段驗證、防幻覺時間鉗制、異常稽核與 3 格總覽圖

由 `stage15_validate_and_contact_sheet.py` 執行：

1. **事件合併、防幻覺視窗鉗制與超長打席「保尾砍頭」**：
   - 讀取所有 `stage1_chunk_XX.json`（及選配 `--extra-json`），過濾非終結事件；若未填局數則繼承 `proxy_map.json` 對應 Chunk 的 `inning_half` 並正規化為 `N上`/`N下`。
   - **得分尾段保護**：偵測 `has_scoring_play` 或得分關鍵字，若有 `runner_scored_sec` 則確保 `re_sec >= runner_scored_sec`；得分打席最短 12s（預設 13s），一般打席最短 5s（預設 9s）。
   - **防幻覺 `raw_end_sec` 視窗邊界鉗制**：若事件具有 `window_id_hint` 且命中 `win_lookup`，自動將 `re_sec` 上限鉗制於 `win.raw_end + 12.0`，防止錯植時間戳把片段拖出所屬視窗。
   - **超長打席「保尾砍頭」（Tail-Preserving Head-Trimming）**：扣除前後緩衝（預設 `pad_before=1.0s`, `pad_after=1.5s`）後，以目標成片上限 **非得分 `19.5s` / 得分 `25.5s`**（留 `0.5s` 餘裕精準對齊 Stage 1.6 Hard Gate #12 的 `20s / 26s`）裁切前端多餘等球畫面，並將原始起點寫入 `stage1_raw_start_sec` 供 Stage 1.6 錨點回溯驗證。
2. **跨 Chunk 重疊去重**：
   - 相鄰事件重疊且「跨來源且起點差 `<14.0s`」或「同半局且起點差 `<12.0s`」視為重複事件並保留較完整者；其餘輕微重疊於中點切開（每段保底 4s）。
3. **8 類自動化異常稽核（`pa_audit_report.json`）**：
   - `opening_runners_on_base`、`needs_review_blind_spots`、`bat_pickup_misidentification_risk`、`incomplete_visual_evidence`（純視覺模式）、`suspected_non_pa_baserunning`、`duplicate_same_batter_pa`、`low_out_count` / `inning_jump`、`in_inning_dropped_gaps`（`>=15s`）。
4. **產出物**：`pa_clips_manifest.json`（同步保存 `stage1_event_type`、`stage1_batter_swung`、選配 `stage1_raw_start_sec`）、`pa_clips_timeline.md`、`pa_audit_report.json`、`pa_review_grid.jpg`（3 格總覽圖，`needs_review` 標橘色 `REVIEW`）。

---

### 4.5 Stage 1.6：官方逐球紀錄解析、16 道硬卡控與核准局部放行

#### 官方解析器（`parse_myscore_pbp.py`）

建議在 Stage 0 Pass 0A **之前**即先執行，以取得半局結構與打席數；輸出 `official_pas.json` 包含 `pas`、`attached_scoring_events`、`non_pa_events_by_inning`、`chronological_events_by_inning`。

#### 16 道硬卡控總表（`stage16_official_reconcile.py`）

| # | 硬卡控代碼（Issue Type） | 檢查邏輯與門檻 | 防呆目的 |
| :---: | :--- | :--- | :--- |
| 1 | `count_mismatch` | 半局偵測打席數 ≠ 官方有效打席數（一般模式即為官網數） | 阻止漏抓或多抓打席（Stage 2A 不可強制跳過） |
| 2 | `semantic_mismatch` | 嚴格比對語意分類（區分 `xbh`、`single`、`error`、`walk_hbp`、`strikeout`、`out_in_play`，僅容許 `single <-> error`） | 避免長打與一安/失誤錯位套標 |
| 3 | `silent_dropped_gap` | 半局內存在與靜音區段重疊且 `>=8s` 的預篩丟棄縫隙 | 防止靜音時段漏抓無聲保送或短打席 |
| 4 | `silent_inning_unverified` | 半局落於 `silent_segments` 且尚未 `audit_verified=true` | 靜音區段計分板常延遲，強制純物理動作覆核 |
| 5 | `baserunning_shift_risk` | 官網該半局含盜壘失敗／牽制／觸殺出局且未全數 `audit_verified` | 防止壘間跑壘出局被當成正式打席導致整局級聯錯位 |
| 6 | `missing_audit_evidence` | `audit_verified=true` 但 `audit_evidence` 為空 | 杜絕未看畫面就蓋章放行（Rubber-stamping） |
| 7 | `action_truth_violation` / `evidence_contradiction` | 需揮棒之官方結果卻標 `batter_swung!=true`，或佐證含「未見／同一名打者／球僮／撿球棒退場」等紅旗詞 | 確保畫面實體動作與官方結果一致，防範撿棒誤認與腦補 |
| 8 | `duplicate_same_batter_pa` | 同半局相鄰兩打席 `batter_enter_sec` 差距 `<=3.0s` | 阻止同一打席被強拆為兩筆打席 |
| 9 | `unexplained_inter_pa_gap` | 同半局相鄰打席間隔 `>120s` 且無 `non_pa_event_anchors` 或換投/長打席說明 | 揪出中間漏抓的靜音保送或短打席 |
| 10 | `missing_scoring_timestamp` | 官方 `has_scoring_play=true` 且已驗證，但缺少落在 `[clip_start, clip_end+0.5]` 內的 `runner_scored_sec` | 確保得分打席對準正確槽位且未截斷跑者回本壘 |
| 11 | `non_pa_order_violation` | 含跑壘出局的半局須於 `non_pa_event_anchors[inn]` 填報起訖秒數，並滿足 `prev_PA.end - 2s <= anchor.start` 與 `anchor.end <= next_PA.start + 2s` | 用時間夾擠保證非打席跑壘事件與前後打席不錯位 |
| 12 | `clip_duration_exceeded` | 非得分片段 `>20s` 或得分片段 `>26s` | 防止把整段多球打席混入單一終結球片段 |
| 13 | `swing_flip_requires_zoom` / `unanchored_swing_requires_zoom` | 將 Stage 1 `batter_swung=false` 翻轉為 `true`，或填入不在 Stage 1 揮棒錨點 `±8s` 內的新時間點，且未經 `zoom_verified=true` | 強制透過 720p 中段 12 格放大圖確認實體揮棒 |
| 14 | `dropped_stage1_swing_anchor` | Stage 1 原先偵測的 `batter_swung=true` 錨點被遺漏且未記載於 `dropped_stage1_anchors_explained[inn]` | 禁止在對帳過程中靜默丟棄 Stage 1 實體揮棒錨點 |
| 15 | `dropped_anchor_requires_zoom` | 欲剔除 Stage 1 揮棒錨點時，原因含撿棒/同打者紅旗詞，或未同時滿足 `zoom_verified=true` 與 `batter_ran_to_first=false` | 防止同側打者撿棒錯覺誤刪真實安打/擊球打席 |
| 16 | `scoring_slot_shift` | 靜音或含跑壘出局半局須明確填報布林值 `runner_crossed_home_plate`，且須完全等於官方 `has_scoring_play` | 雙向核對得分槽位，杜絕把得分跑者硬凹成球僮 |

#### 關鍵補充機制

- **防偽造砍頭錨點比對（`_matches_stage1_anchor`）**：除了直接比對 `clip_start_sec` 與 Stage 1 錨點的距離外，若片段經 Stage 1.5「保尾砍頭」留存 `stage1_raw_start_sec`，亦須同時滿足 `|stage1_raw_start_sec - anchor.raw_start_sec| <= 2.0` 且 `clip_start_sec` 仍落於 `[anchor.raw_start_sec - 4.0, anchor.raw_end_sec + 4.0]`，避免偽造欄位繞過錨點檢查。
- **核准來源截斷／黑屏局部放行（`--allow-partial`）**：
  - 僅在任務明確核准截斷／黑屏時使用；必須在 `pa_clips_manifest.json` 寫明 `"allow_partial": true`、`"truncated_source": true` 與 `"missing_official_pas_by_inning"`（每個受影響半局提供 `1-based` `missing_indices` 與非空 `reason`）。
  - 格式不合法會觸發 `invalid_partial_declaration` 阻擋；整半局皆缺漏且 `det_list` 為空時自動列為 `clean_innings`；非打席跑壘出局事件的 `after_pa_index` 亦會自動重映射至有效 `off_list` 位置。未列冊的漏抓／多抓仍照常觸發 `count_mismatch` 硬卡控。
- **自動複檢素材與報告更新**：對衝突半局自動產出 `<=150s`（15s 重疊）`640x360` 12fps 稽核片、`zoom_<inn>_<pa_id>.jpg`、`zoom_drop_<inn>_<sec>s.jpg` 與 `farfield_<inn>_<pa_id>_p1/p2.jpg`，交由**全新 Stage 1.6 Subagent（每隻最多 1–2 個衝突半局）**覆核，每次執行後自動重新呼叫 `_audit_and_report()` 更新 `pa_audit_report.json`。

---

### 4.6 Stage 2A / 2B：視覺無損渲染、流一致性硬卡控與慢動作抽取

1. **Stage 2A 硬卡控守門（`verify_official_audit_gate`）**：
   - 若存在 `official_conflict_report.json`，檢查 `unresolved_innings`、`count_mismatch` 與總打席數一致性。
   - **不可繞過條款**：只要有 `count_mismatch` 或總打席數不符，即使傳入 `--force-skip-audit` 仍強制拋出 `RuntimeError` 中斷；在核准的 `allow_partial` 模式（`report.allow_partial` 且 `documented_missing_official_count > 0` 且 `manifest.truncated_source` 或 `manifest.allow_partial` 為 `true`）下，改以 `total_official - documented_missing_official_count` 進行不可繞過比對。
2. **視覺無損渲染與統一繁中角標（`stage2a_render_1080p60.py` → `stage2a_render_highlights.py`）**：
   - 預設參數：`--fps 0`（自動探測原生 FPS，上限 60）、**`--crf 17`**、**`--preset fast`**、**`--keyframe-sec 2.0`**（固定 2 秒 GOP 供 Stage 3 乾淨無損切分）、**`--max-size-mb 0`**（預設停用 75 MB 二次壓縮，僅顯式傳入 `>0` 時才啟用自動 CRF 調升）、`--workers 2`（單進程 `-threads 1`）。
   - 音訊固定使用 `build_audio_codec_args()` 轉出 `44100 Hz / 2ch / 128k AAC`。
   - 左上角 `drawtext` 角標透過 `resolve_clip_badge_label()` 優先讀取 `official_event_zh` / `event_label_zh` / `event_type_zh`，並在 `needs_review` 時標示 `待確認`。
   - **增量重渲（`--only-pas PA_07,PA_14`）**：僅重渲指定或缺失之片段，嚴禁手寫臨時 FFmpeg 指令覆寫 `clips_hq/PA_XX.mp4`。
   - 合併前強制執行 **`verify_stream_uniformity()`**（提供 `--auto-normalize-audio` 救援既有混雜音訊取樣率之舊檔），通過後才以 `-f concat -c copy -movflags +faststart` 無損合成最終 MP4。
3. **渲染後零容忍抽檢（`SKILL.md` 規定，阻擋 Stage 3 上傳）**：
   - 抽取第 3 秒影格檢查繁中字型，並針對衝突、靜音、位移 `>3s` 或 `needs_review` 片段組裝 `<=3 分鐘` 的 `640x360` 15fps 複檢合輯直接目視確認。
4. **Stage 2B 慢動作力學抽取（`stage2b_slowmo_mechanics.py`）**：
   - 支援函式呼叫與獨立 CLI：`--hq-video`、`--manifest`、`--out-dir`、`--encoder libx264`、`--slow-factor 4.0`（0.25x 無聲）、`--max-clips 10`（每段最長 8s），輸出至 `<out-dir>/slowmo_mechanics/PA_XX_slowmo.mp4`。

---

### 4.7 Stage 3：無損分段封裝與 Google Drive 並行歸檔

1. **場次資料夾命名規範（`<folder_prefix>`）**：
   - 有官方逐球紀錄：`<YYYYMMDD>_<official_game_id>_<yt_video_id>_<game_name>`
   - 無官方逐球紀錄：`<YYYYMMDD>_<yt_video_id>_<game_name>`（多 URL 比賽取首段 11 碼 `yt_video_id`）
   - 上層目錄：`pirates_baseball/highlights`（verified ID `1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5`）。
2. **無損分段演算法（`scripts/stage3_lossless_segment.py`）**：
   - 先對所有 `clips_hq/PA_XX.mp4` 執行 **`verify_stream_uniformity()`** 硬卡控（支援 `--auto-normalize-audio`）。
   - 連續一般打席（`<=6.2 MB`）採貪婪分組，保留 `0.08 MB` mux overhead 緩衝，以 `-f concat -c copy -movflags +faststart` 封裝為 `<prefix>_partXX_PA01-PA04.mp4`（單打席為 `_partXX_PA05.mp4`）；若 mux 後意外超標則彈出尾端重打包。
   - 任一**單一超大打席（`>6.2 MB`）**自動呼叫 `_split_single_pa_lossless()`，以 `-c copy -f segment -reset_timestamps 1 -segment_format_options movflags=+faststart` 於 2 秒關鍵幀邊界無損切分並動態收緊秒數（最多 7 次重試），命名為 `<prefix>_partXX_PA05a.mp4`、`<prefix>_partXX_PA05b.mp4`...（超過 26 段改 `_s27`）。
   - 產出 `concat_list.txt`（本地 `ffmpeg -f concat -safe 0 -i concat_list.txt -c copy full.mp4` 零損還原）與 `segments_manifest.json`（含 `stream_uniformity` 驗證紀錄）。
3. **並行批次上傳**：
   - 成片 `<=6.5 MB` 時直接上傳完整 MP4；`>6.5 MB` 時建立 `mp4_segments/` 子資料夾，**每回合並行 5–8 個 `drive:create_file` 呼叫**上傳分段檔（嚴禁單檔輪詢），於最後一批併同上傳 `segments_manifest.json`（`application/json`）、`concat_list.txt`（`application/octet-stream`，避免被轉為 Google Doc）以及 4 份伴隨檔（`pa_clips_timeline.md`、`pa_clips_manifest.json`、`pa_audit_report.json`、`pa_review_grid.jpg`）。

---

## 5. 關鍵資料契約（Core JSON Schemas）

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

### 5.2 `source_merge_map.json` / `hq_merge_map.json`（多段比賽自動合併紀錄）

- 頂層欄位：`part_count`、`video_merge_mode`（`lossless_copy` 或 `normalized_reencode`）、`audio_merge_mode`（`duration_aligned_aac_44100` 或 `none`）、`total_duration_sec`、`title`（`source_merge_map.json` 含）、`parts[]`。
- 每筆 `parts[]`：`part_index`、`label`、`video_id`、`duration_sec`、`merged_start_sec`、`merged_end_sec`、`merged_start_hms`、`merged_end_hms`。

### 5.3 `proxy_map.json`（Stage 0 輸出 → Stage 1 / 1.5 / 1.6 共用）

- 頂層欄位：`source`、`raw_duration_sec`、`pure_visual_mode`、`chunk_mode`（`half_inning_first` 或 `time_capped_150s` / `time_capped_210s`）、`max_chunk_sec`、`overlap_sec`、`total_windows`、`total_proxy_sec`、`silent_segments`、`half_inning_scan_grids`、`chunks`。
- 每個 Chunk 包含：`chunk_id`、`file`、`proxy_duration_sec`、`size_mb`、`raw_start`、`raw_end`、`inning_half`、`part_index`、`part_total`、`offense_jersey`、`defense_jersey`、`windows`（`window_id`、`proxy_start/end` ↔ `raw_start/end` 映射）。

### 5.4 `pa_clips_manifest.json`（核心單一真相清單）

- 頂層欄位：`source`、`title`、`raw_duration_sec`、`pure_visual_mode`、`chunk_mode`、`total_plate_appearances`、`total_highlight_sec`、`clips[]`；選配：`non_pa_event_anchors`、`dropped_stage1_anchors_explained`，以及核准截斷／黑屏時之 `allow_partial`、`truncated_source`、`missing_official_pas_by_inning`。
- 每筆 `clips[]` 欄位：
  - 時間與結果：`pa_id`、`pa_index`、`window_id_hint`、`clip_start_sec`、`clip_end_sec`、`duration_sec`、`raw_start_hms`、`raw_end_hms`、`stage1_raw_start_sec`（經保尾砍頭時寫入）、`event_type`、`stage1_event_type`、`event_type_zh`、`official_event_zh` / `event_label_zh` / `official_batter`（對帳後選填）、`inning_half_guess`、`summary_zh`。
  - 純視覺與對帳證據：`pa_end_trigger`、`batter_profile`、`batter_enter_sec`、`batter_swung`、`stage1_batter_swung`、`pre_pitch_bases`、`pre_pitch_outs`、`post_play_outs`、`visual_evidence.{fielder_reaction, batter_trajectory_past_1b, throw_and_umpire_gesture, exiting_player_identity}`、`review_status`、`blind_spot_clues`、`has_scoring_play`、`runner_scored_sec`、`runner_crossed_home_plate`、`audit_verified`、`audit_evidence`、`zoom_verified`、`needs_deep_mechanics`、`confidence`。

### 5.5 `official_conflict_report.json`（Stage 1.6 對帳報告 → Stage 2A 守門）

- 頂層欄位：`total_detected`、`total_official`、`allow_partial`、`documented_missing_official_count`、`expected_captured_official`、`missing_official_pas_by_inning`（局部放行時）、`conflicted_innings[]`、`unresolved_innings[]`、`required_audit_clips[]`、`required_zoom_crops[]`、`required_far_field_zooms[]`、`clean_innings[]`。

### 5.6 `segments_manifest.json`（Stage 3 無損分段清單）

- 頂層欄位：`prefix`、`max_mb`、`total_pas`、`total_segments`、`total_size_mb`、`split_oversized_pas[]`、`stream_uniformity`（`video_signature`、`audio_signature`、`normalized_files`）、`concat_list`、`segments[]`（含 `part`、`filename`、`path`、`size_mb`、`pa_ids`、`split_subpart`、`subpart_index`、`subpart_total`）。

---

## 6. VM 環境實務要點與防雷設計（Gotchas）

1. **`/working_dir` 前置檢查與 `/tmp` 隔離工作目錄**：呼叫 `get_skill_resources` 前先以 `Cwd: "/tmp"` 執行 `df -h /working_dir`；若 `<3 GB`，逐條獨立執行 `rm -rf <old_intermediate>`（禁止串接，不刪 `skills/` 與當前對話）。所有大型中繼檔與交付物（`raw_hq.mp4`、`raw_360p.mp4`、`proxy_chunks/`、`clips_hq/`、`out/`、`mp4_segments/`）統一存放於 `/tmp/baseball_pa_<game_id>/`，**嚴禁寫入 `/dev/shm/raw_hq.mp4`** 或 `/working_dir`。
2. **嚴格單指令循序執行（防並行衝突與政策攔截）**：每回合最多執行 **1 條** VM bash 指令（避免 `uVM has an active operation in progress`）；核心 Python 腳本一律以獨立單行指令執行，**嚴禁使用 `&&` 或 `;` 串接**（避免 `POLICY_DECISION_DENY`）。
3. **10 分鐘 VM 逾時恢復機制**：若 Stage 0 或 Stage 2A 逾時，切勿立即重跑同腳本；先獨立執行 `pgrep -af ffmpeg` 與 `ls -lh <work_dir>` 確認無殘留 `ffmpeg` 仍在寫入 `.part` 檔，必要時清理不完整 `.part` 後再從對應 `--step` 續跑。
4. **防幻覺分段、波次隔離與固定單一主模型**：25 分鐘以上比賽一律採半局優先分段（含音訊＋計分板＋官方紀錄用 `<=210s`，純視覺／無計分板／無官方紀錄用 `<=150s`，固定 `18s` 重疊）；Stage 1 以 **`waves of 4`** 派發全新 Subagent，Stage 1 與 Stage 1.6 全面禁用 `send_message` 重用，並全程維持**單一固定主模型**（防止 prompt cache invalidation）。
5. **流一致性硬卡控與禁止手寫臨時 FFmpeg**：Stage 2A 與 Stage 3 均強制執行 `verify_stream_uniformity()`。局部重渲務必透過 `stage2a_render_1080p60.py --only-pas PA_XX,...`（僅在修復歷史混雜音訊舊檔時才附加 `--auto-normalize-audio`），絕不手寫臨時 FFmpeg 覆寫 `clips_hq/PA_XX.mp4`。
6. **Google Drive 10 MB 下載限制與 Stage 3 並行上傳**：`drive:download_file_content` 單檔上限 `10 MB`，大檔由 `download_drive_source.py` 直拉（若遇 `DRIVE_AUTH_REQUIRED` 絕不私自更改權限）。成片超過 `6.5 MB` 時一律透過 `stage3_lossless_segment.py --max-mb 6.2` 無損分段，並以 **每回合 5–8 檔並行批次上傳**至 Google Drive。
