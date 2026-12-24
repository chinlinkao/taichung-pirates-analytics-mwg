# Phase 5 (v3.1) 實作規格書：私有版 Statcast（跨場個人精華產生器 × 戰情儀表板聯動）

> **文件用途**：本文件為交付給 Coding Agent（AGY）之工程實作規格書。
> **目標專案**：台中小海盜棒球數據庫｜2024–2026 戰情與成長看板（`taichung-pirates-analytics-mwg`，GitHub Pages 靜態網站 ＋ 影音自動化管線）
> **核心優先級**：**P0 跨場個人精華產生器（`build_player_reel.py`）** ＞ P1 影音索引與名冊標準化 ＞ P2 戰情看板串接與挑片車 ＞ P3 YouTube 章節自動化與安全回填。

---

## 0. AGY 實作前必做：倉庫盤點與 Schema 對齊（Phase 0）

在撰寫任何程式碼之前，AGY **必須**先掃描現有倉庫並產出簡要對齊紀錄（`docs/phase_5_discovery_notes.md`），確認以下事實後再套用至後續實作，**禁止猜測硬編碼欄位名稱**：

1. **前端技術棧與建置路徑**：確認是 Vanilla JS / Vite / React / Vue / Next.js，靜態資料目錄（如 `public/data/` 或 `data/`），以及現有亮暗色主題變數（`color-scheme`）與無障礙結構（`#main-content`）。
2. **現有數據 Schema 與主鍵**：
   - 球員主鍵格式（如 `player_id`、背號或姓名）與**隱私顯示規範**（公開網站是否顯示全名、綽號或遮罩名稱如 `王〇〇`）。
   - 場次主鍵格式（如 `game_id`、日期、對手、盃賽名稱 `tournament`）。
   - Box Score 顆粒度：確認現有網頁是「逐打席（PA-by-PA）」還是「單場彙總打擊成績（per-game batting line）」，以決定步驟五播放圖示的掛載模式。
3. **既有影音管線介面**：檢查現有 `game_manifest.json` 實際欄位、Google Drive 存取方式（`rclone` / Google Drive API / 本地掛載目錄）與現有 YouTube 上傳腳本位置。
4. **執行環境檢查**：確認本地／CI 環境的 Python 版本（建議 `>= 3.10`）、`ffmpeg` / `ffprobe` 是否可用，以及是否有硬體編碼器（`h264_videotoolbox` / `h264_nvenc`）。

---

## 1. 系統總體架構與公私資料分流

為兼顧 **GitHub Pages 載入效能（`<= 500 KB`）**、**Google Drive 路徑隱私安全**與**靜態網頁無後端限制**，採用「單一管線產出雙索引 ＋ 配方檔（Recipe）橋接」架構：

```text
[既有影音產出] game_manifest.json + Drive 單打席切片 + YT Video ID
        │
        ▼  scripts/build_highlights_index.py (經 Roster Mapping Table 清洗 + ffprobe 驗證)
   ┌────┴────────────────────────────────────────┐
   │                                             │
   ▼ (公開靜態資源，部署至 GitHub Pages)            ▼ (私有機密／本地工作區，加入 .gitignore)
public/data/highlights_index.json           data/private_clip_catalog.json
(正規化 games{} + players{}，無 Drive 路徑)   (含 drive_file_id / 路徑 / sha256 / 媒體規格)
   │                                             │
   ▼                                             │
[戰情與成長看板 Web SPA]                          │
 • 逐場/球員頁點擊直達揮棒瞬間                     │
 • YouTube IFrame 跨場連播（Virtual Playlist）    │
 • 「精華挑片車」匯出 reel_recipe.json ───────────┼──▶ scripts/build_player_reel.py
                                                 │     • 支援 CLI 條件篩選 或 --recipe 匯入
                                                 │     • 平行快取下載 + 雙軌 FFmpeg 拼接引擎
                                                 │     • 輸出 16:9 / 9:16 MP4 + YT 章節 + 報告
                                                 ▼
                                           outputs/reels/<player>_<tag>.mp4
```

---

## 2. 資料契約（Data Contracts）

### 2.1 球隊名冊標準化對照表（`config/roster_mapping.yaml`）
統一 2024–2026 各場次可能出現的綽號、簡稱、背號變更與錯別字：

```yaml
version: 1
players:
  - player_id: "P_012"                 # 對應現有看板主鍵（依 Phase 0 盤點調整）
    canonical_name: "王小明"            # 內部標準名
    public_display_name: "王〇〇"       # 公開網頁與公開精華字幕顯示名（依現有隱私規範）
    jersey_numbers: ["12", "7"]        # 歷年背號（首個為最新背號）
    aliases: ["小明", "阿明", "王小銘", "#12"]
    active_seasons: [2024, 2025, 2026]
```

### 2.2 公開前端影音索引（`public/data/highlights_index.json`）
透過 `games` 字典正規化消除重複 URL 與場次字串，嚴格排除 Google Drive 內部路徑：

```json
{
  "schema_version": "3.1",
  "generated_at": "2026-12-23T15:00:00Z",
  "games": {
    "20260412_G01": {
      "date": "2026-04-12",
      "season": 2026,
      "tournament": "諸羅山盃",
      "opponent": "○○少棒",
      "yt_id": "xyz123abcde",
      "total_duration_s": 842
    }
  },
  "players": {
    "P_012": {
      "name": "王〇〇",
      "jersey": "12",
      "reels": [
        {
          "title": "2026 年度個人長打精華",
          "season": 2026,
          "yt_id": "reel987zyxw",
          "created_at": "2026-12-23"
        }
      ],
      "highlights": [
        {
          "clip_id": "20260412_G01__PA_01",
          "g": "20260412_G01",
          "pa": "PA_01",
          "inn": "1上",
          "role": "batting",
          "ev": "2B",
          "rbi": 2,
          "tags": ["clutch", "rbi"],
          "desc": "左外野深遠二壘安打（2打點）",
          "t": 12,
          "d": 14.5
        }
      ]
    }
  }
}
```

### 2.3 私有切片總表（`data/private_clip_catalog.json`，列入 `.gitignore`）
供 `build_player_reel.py` 使用，以 `clip_id` 對應每段原始單打席切片：

```json
{
  "schema_version": "3.1",
  "generated_at": "2026-12-23T15:00:00Z",
  "clips": {
    "20260412_G01__PA_01": {
      "player_id": "P_012",
      "game_id": "20260412_G01",
      "date": "2026-04-12",
      "season": 2026,
      "tournament": "諸羅山盃",
      "opponent": "○○少棒",
      "pa_id": "PA_01",
      "inning": "1上",
      "role": "batting",
      "event_type": "2B",
      "rbi": 2,
      "tags": ["clutch", "rbi"],
      "desc": "左外野深遠二壘安打（2打點）",
      "storage": {
        "drive_path": "games/20260412_G01/clips/PA_01.mp4",
        "drive_file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz",
        "file_size_bytes": 18452310,
        "sha256": null
      },
      "media": {
        "duration_s": 14.52,
        "width": 1920,
        "height": 1080,
        "fps": "60/1",
        "vcodec": "h264",
        "pix_fmt": "yuv420p"
      }
    }
  }
}
```

### 2.4 精華挑片配方檔（`reel_recipe.json`）
可由網頁端「精華挑片車」匯出，或由 CLI `--save-recipe` 產生，確保「挑片」與「算圖」完全解耦且可重現：

```json
{
  "schema_version": "1.0",
  "title": "王〇〇 2024-2026 成長長打精華",
  "subtitle": "台中小海盜｜2024–2026 精華特輯",
  "player_id": "P_012",
  "mode": "showcase",
  "aspect": "16:9",
  "loudnorm": true,
  "include_intro": true,
  "include_outro": true,
  "overlay": "lower_third",
  "clip_ids": [
    "20241103_G04__PA_05",
    "20250518_G02__PA_03",
    "20260412_G01__PA_01"
  ]
}
```

---

## 3. 核心模組實作（P0）：跨場個人精華產生器

### 3.1 建議專案目錄結構
勿將所有邏輯塞入單一巨型腳本，請依職責模組化：

```text
config/
  roster_mapping.yaml              # 球隊名冊與別名對照表
  reel_presets.yaml                # 預設視覺模板（色票、字體、賽事浮水印位置）
assets/
  fonts/                           # 內建思源黑體 NotoSansTC-Bold.ttf（避免系統缺字體）
  logos/                           # 球隊隊徽 PNG（若倉庫已有則沿用）
tools/
  player_reel/
    __init__.py
    models.py                      # Dataclasses / Pydantic 模型（Clip, ReelConfig, ProbeSpec, BuildReport）
    roster.py                      # 名冊載入、別名標準化與無法匹配警告清單
    catalog.py                     # 篩選、排序、去重、事件/RBI/盃賽查詢與配方檔讀寫
    storage.py                     # 抽象下載層（LocalMount / Rclone / GDriveAPI）+ 本地快取 + 平行重試
    probe.py                       # Strict FFprobe 指紋分析與規格相容性檢查
    transcoder.py                  # 標準化轉碼器（硬體加速自動偵測、HDR→SDR、無聲補軌、Loudnorm）
    graphics.py                    # Pillow 渲染片頭卡、片尾統計卡、每段左下角 Lower-Third PNG、9:16 構圖
    assembler.py                   # 雙軌拼接引擎（Fast 無損 vs Showcase 轉播級）+ 輸出章節與報告
    chapters.py                    # 共用 YouTube 章節格式化與「>=10秒防呆合併」演算法
scripts/
  build_highlights_index.py        # 索引建置腳本（同時產出 public + private 兩份 JSON）
  build_player_reel.py             # CLI 主入口（跨場個人精華產生器）
  sync_yt_chapters.py              # YouTube 單場上架章節寫入與歷史配額排程回填
tests/
  test_player_reel_e2e.py          # 離線端對端測試（使用 FFmpeg synthetic 異質影片夾具）
  test_chapters_validator.py       # YouTube 章節 10 秒門檻與邊界條件單元測試
  test_roster_and_catalog.py       # 名冊清洗、RBI/事件/盃賽篩選與 JSON 體積測試
```

### 3.2 CLI 規格（`scripts/build_player_reel.py`）
必須支援以下參數與操作體驗（建議使用 `typer` 或 `argparse` + `rich` 進度條）：

```bash
# 範例 1：極速無損模式（篩選 2026 長打或帶打點打席，依時間排序）
python scripts/build_player_reel.py \
  --player P_012 \
  --season 2026 \
  --events 2B,3B,HR \
  --or-min-rbi 1 \
  --sort chronological \
  --mode fast \
  --output outputs/reels/P012_2026_fast.mp4

# 範例 2：轉播級成長特輯（2024–2026 跨三季、含片頭數據卡＋左下角資訊條＋音量平衡）
python scripts/build_player_reel.py \
  --player "王小明" \
  --date-range 2024-01-01:2026-12-31 \
  --events 2B,3B,HR \
  --sort impact \
  --max-duration 180 \
  --mode showcase \
  --loudnorm \
  --output outputs/reels/P012_2024_2026_showcase.mp4

# 範例 3：由網頁端「挑片車」匯出的配方檔直接產出 IG Reels / YT Shorts 直式版
python scripts/build_player_reel.py \
  --recipe downloads/reel_recipe.json \
  --aspect 9:16 \
  --output outputs/reels/P012_shorts.mp4

# 範例 4：僅預覽清單與耗時估算，不下載也不轉碼
python scripts/build_player_reel.py --player P_012 --events HR,3B,2B --dry-run
```

**完整 CLI 參數清單**：
- 來源與篩選：
  - `--recipe <path>`：載入 `reel_recipe.json`（若指定則以配方內 `clip_ids` 順序為主，其他輸出旗標仍可覆寫）。
  - `--player <id|name|jersey>`：透過 `roster.py` 解析為唯一 `player_id`。
  - `--season <2024|2025|2026|all>`、`--date-range <YYYY-MM-DD:YYYY-MM-DD>`、`--tournament <keyword>`。
  - `--role <batting|pitching|defense|all>`（預設 `batting`）。
  - `--events <comma-list>`（如 `2B,3B,HR`）、`--min-rbi <int>`、`--or-min-rbi <int>`（支援「長打 **或** 帶打點」聯集查詢）、`--tags <comma-list>`。
  - `--sort <chronological|reverse|impact>`：
    - `chronological`：依日期與打席序（呈現球員成長軌跡）。
    - `impact`：權重分數 `HR(100) > 3B(75) > 2B(55) > RBI×15 > WEB_GEM(50) > K_PITCH(40) > 1B(25)`，同分依日期新到舊。
  - `--max-clips <int>`、`--max-duration <seconds>`（依排序截斷至上限秒數內）。
- 渲染與品質控制：
  - `--mode <fast|showcase>`（預設 `fast`）。
  - `--aspect <16:9|9:16>`（預設 `16:9`；`9:16` 採「模糊背景填充 ＋ 中央高畫質主畫面 ＋ 上方標題／下方賽事資訊」避免棒球揮棒與外野軌跡被硬裁切）。
  - `--loudnorm / --no-loudnorm`（`showcase` 模式預設開啟）。
  - `--bgm <mp3/wav path>` 與 `--bgm-volume <0.0-1.0>`（選用背景音樂自動混音與淡出）。
  - `--storage <auto|local|rclone|gdrive>`、`--cache-dir <.cache/player_reel>`、`--workers <4>`。
- 除錯與輔助：
  - `--dry-run`：印出命中清單表格（日期、盃賽、對手、事件、片長、本地快取命中狀態、總片長估算）。
  - `--save-recipe <path>`：將本次篩選結果存為 `reel_recipe.json`。
  - `--keep-temp`：保留中介檔以利除錯。

### 3.3 雙軌無縫拼接引擎規格（解決 FFmpeg `-c copy` 隱性崩潰）

#### A. 標準規格（`CANONICAL_SPEC`）
- Video: `H.264 (High Profile)`, `1920x1080` (或 `1080x1920` for `9:16`), **CFR `60` fps**（`fps=60`）, `pix_fmt=yuv420p`, `color_primaries=bt709`, `color_trc=bt709`, `colorspace=bt709`, `video_track_timescale=90000`。
- Audio: `AAC-LC`, `48000 Hz`, `stereo (2ch)`, `192k`。
- Container: MP4 with `-movflags +faststart`（確保網頁、LINE、iOS 預覽可秒開）。

#### B. Strict FFprobe 指紋校驗（`probe.py`）
每支切片串接前執行 `ffprobe -v quiet -print_format json -show_format -show_streams`，建立 `ClipFingerprint`：
1. `vcodec`, `profile`, `width`, `height`, `pix_fmt`
2. `color_transfer` / `color_space`（特別偵測 `arib-std-b67` HLG 與 `smpte2084` PQ 等手機 HDR 格式！）
3. `avg_frame_rate` vs `r_frame_rate`（若兩者偏差 `> 2%` 視為 VFR 變動幀率，強制轉 CFR）
4. `time_base`（`video_track_timescale` 不一致時易觸發 `-c copy` 時間軸跳動）
5. `has_audio`, `acodec`, `sample_rate`, `channels`

#### C. 拼接執行策略（`assembler.py`）
1. **Fast 模式（`--mode fast`，無疊字與裁切需求）**：
   - 若所有選定切片彼此指紋 **100% 一致**且非 VFR、非缺失音軌：直接使用 FFmpeg `concat demuxer`（`-f concat -safe 0 -i list.txt -c copy -movflags +faststart`）完成無損串接。
   - 若有**部分切片**規格不符（如 720p30 舊檔、iPhone HDR、無音軌、44.1kHz）：**僅對該少數異常切片**執行標準化轉碼並寫入快取 `.cache/player_reel/normalized/<clip_id>_<spec_hash>.mp4`，確認全部對齊 `CANONICAL_SPEC` 後再以 `-c copy` 串接！
   - 若某切片**完全沒有音軌**（`has_audio=False`）：自動以 `anullsrc=channel_layout=stereo:sample_rate=48000` 注入等長靜音軌，防止整條音軌提前中斷或錯位。
   - 若偵測到 **10-bit HDR** 切片：先以 `zscale` / `tonemap`（若 FFmpeg 支援）或安全 fallback `format=yuv420p` 轉為標準 SDR Rec.709，避免畫面發灰泛白。
2. **Showcase 模式（`--mode showcase`）**：
   - 使用 **Pillow** 預渲染高解析度透明 PNG（採用專案內建 `NotoSansTC-Bold.ttf`，杜絕 FFmpeg `drawtext` 跨平台字體路徑與中文跳脫地雷）：
     - **片頭卡（3.0 秒）**：球員顯示名、背號、年份區間、本片精華統計摘要（例：`18 支精華 • 3 全壘打 • 7 二壘安打 • 14 打點`）。
     - **每段左下角 Lower-Third 資訊條 PNG**：顯示 `2026/04/12 諸羅山盃 vs ○○少棒` ＋ `1上｜左外野二壘安打 (2打點)`，疊加於切片前 0.3s 至結束前 0.3s。
     - **片尾卡（3.0 秒）**：球隊名稱、成長數據亮點與看板網址／QR Code（選配）。
   - 每段單獨疊圖、執行單段 `loudnorm=I=-16:TP=-1.5:LRA=11` 與頭尾 `0.25s` 微淡入淡出，輸出為符合 `CANONICAL_SPEC` 的片段快取，最後將 `[片頭, 片段1..N, 片尾]` 以 `-c copy` 秒速無損合併（大幅節省多段 `xfade` 濾鏡圖造成的記憶體暴衝，且下次重排順序時快取直接命中！）。
   - **硬體編碼器自動偵測**：依序探測 `h264_videotoolbox`（macOS Apple Silicon）→ `h264_nvenc`（NVIDIA）→ `libx264 -preset veryfast -crf 18`（通用 CPU），兼顧速度與畫質。

### 3.4 雲端儲存抽離與快取（`storage.py`）
- 定義統一介面 `ClipStorageBackend.fetch(clip_meta, dest_path)`：
  1. `LocalMountBackend`：讀取本地 Google Drive 同步目錄或本機硬碟路徑（最快，零 API 延遲）。
  2. `RcloneBackend`：呼叫 `rclone copyto <remote>:<drive_path> <dest>`（適合 NAS / CI / 無桌面掛載環境）。
  3. `GDriveAPIBackend`：透過 Service Account / OAuth 以 `drive_file_id` 下載。
- **快取驗證與容錯**：
  - 本地原片快取路徑：`.cache/player_reel/raw/<clip_id>.mp4`。命中且 `file_size_bytes`（或 `sha256`）吻合即跳過下載。
  - 使用 `ThreadPoolExecutor(max_workers=4)` 平行下載，失敗採指數退避重試 3 次。
  - 若個別切片於雲端遺失或損毀（`ffprobe` 失敗），**不可中斷整支精華產出**；記錄至 `skipped_clips` 並於終端輸出醒目警告。

### 3.5 產出物規範（每執行一次固定輸出 3 檔）
1. `<output>.mp4`：最終個人精華影片（`+faststart`）。
2. `<output>.chapters.txt`：可直接貼上 YouTube 的個人精華進度條章節（通過 10 秒防呆驗證）。
3. `<output>.report.json`：完整建置報告（耗時、使用快取數、重編碼數、跳過清單、每支切片於成品內的精準起訖秒數）。

---

## 4. YouTube 逐打席章節自動化與配額安全回填（P3）

### 4.1 強制合規的章節產生器（`tools/player_reel/chapters.py`）
YouTube 官方強制規定手動章節須符合：**首行從 `00:00` 開始、至少 3 個遞增時間戳、且每一章節（包含最後一個章節至影片結尾）必須 $\ge 10$ 秒**，否則整支影片章節會靜默失效。

實作規範：
1. 依 `game_manifest.json` 內各切片的**實際 `ffprobe` 秒數**（非估算值）累加起點時間 `start_s`。
2. 執行 **10 秒防呆合併演算法**：
   - 若第一個切片起始點 `> 0`（如有開場片頭），自動補上 `00:00 開場`。
   - 依序掃描相鄰章節差值：若某章節長度 `< 10` 秒，將該打席標籤合併至前一章節（例：`01:24 2上 王〇〇(2B) / 林〇〇(1B)`），或於最後一章距結尾 `< 10` 秒時併入倒數第二章。
   - 總章節數 `< 3` 時，不寫入章節區塊並記錄 `warning`。
   - 確保最終影片說明欄總字數 `<= 4,900` 字元（YouTube 上限為 5,000 字元）。
3. **非破壞性局部更新**：使用固定標記區塊包裹章節文字，避免覆蓋影片原有介紹文字：
   ```text
   --- 打席章節 (Auto-Generated) ---
   00:00 開場
   00:12 1上 王〇〇 - 左外野二壘安打
   ...
   --- END CHAPTERS ---
   ```

### 4.2 歷史場次批次安全回填（`scripts/sync_yt_chapters.py`）
- 支援 `--mode single --game-id <id>`（新賽上架後即時寫入）與 `--mode backfill --daily-limit 20 --dry-run`。
- **Read-Modify-Write 安全流程**：先呼叫 `videos.list(part="snippet")`（1 unit）取得現有 `title`、`categoryId`、`tags`、`description`，僅替換標記區塊後，再呼叫 `videos.update(part="snippet")`（50 units），防止 API 清空或拒絕未帶入的必填欄位。
- **配額與冪等控管**：
  - 寫入 `data/yt_chapter_backfill_state.json` 記錄每場 `chapters_hash` 與 `updated_at`，內容未變更者自動跳過不耗配額。
  - 預設每日上限 `20` 支（約耗 1,020 units / 日配額 10,000 units，且與 `videos.insert` 獨立上傳桶互不干擾）；遇到 `403 quotaExceeded` 立即優雅中止並保留進度。

---

## 5. 戰情儀表板雙向串接與「網頁挑片車」（P2）

需完全遵循 Phase 0 盤點確認的現有框架、亮暗色主題變數（`color-scheme`）與無障礙鍵盤操作規範：

### 5.1 資料載入與防禦設計
- 非同步 fetch `data/highlights_index.json`（單例快取於前端狀態），若檔案尚未建置或載入失敗，**網頁原有數據分析功能必須 100% 正常運作（優雅降級，不拋出未捕捉例外）**。

### 5.2 逐場 Box Score 與球員打擊紀錄播放入口
- 依 Phase 0 盤點結果自動適配：
  - **若現有 Box Score 為逐打席表格**：於該打席旁渲染精簡播放按鈕（▶），點擊開啟側邊影音抽屜（Slide-over Drawer）直達 `start_s`。
  - **若現有 Box Score 為單場球員彙總列**：於該球員列旁顯示「▶ 3」徽章，點擊開啟抽屜並於播放器下方列出該場所有打席切片清單供一鍵切換。
- 球員個人頁（Player Profile）：
  - 若 `players[pid].reels` 非空，於頂部顯示 **「年度個人精華」精選卡片**。
  - 於球員打擊／成長紀錄區新增「影音精華」分頁或篩選器（依球季 2024/2025/2026、盃賽、長打/打點過濾）。

### 5.3 零後端跨場連播（Virtual Playlist Player）＋ 精華挑片車（Reel Builder Cart）
讓教練、家長與球員在靜態 GitHub Pages 上即可立即體驗跨場精華，同時無縫銜接本地 `build_player_reel.py`：
1. **跨場連續播放（YouTube IFrame Player API）**：
   - 使用者篩選任一球員的跨場打席後，點擊 **「▶ 連續播放全部精華」**，播放器自動依序載入不同場次的 `yt_id`，透過 `loadVideoById({ videoId, startSeconds: t, endSeconds: Math.ceil(t + d) })` 實現跨多場影片的無縫自動跳轉連播，並於畫面下方同步高亮當前播放的比賽資訊（日期、盃賽、對手、事件）。
2. **視覺化精華挑片車（Reel Builder Cart）**：
   - 使用者可勾選／取消個別打席、上下調整播放順序、選擇模板（`fast` / `showcase`、`16:9` / `9:16`）。
   - 提供兩個一鍵操作按鈕：
     - **「下載剪輯配方檔（`reel_recipe.json`）」**
     - **「複製產生器指令」**：自動複製 `python scripts/build_player_reel.py --recipe reel_recipe.json --output outputs/reels/<name>.mp4` 至剪貼簿。

---

## 6. 分階段實作里程碑與離線測試規格

AGY 請依序完成以下里程碑，每完成一個階段必須跑完對應驗證指令：

| 里程碑 | 交付項目 | 必須通過的驗證方式 |
| :--- | :--- | :--- |
| **M0：盤點對齊** | 產出 `docs/phase_5_discovery_notes.md` 與 `config/roster_mapping.yaml` 初版 | 確認前端框架、主鍵格式、隱私規範與現有管線介面 |
| **M1：核心引擎（P0）** | 完成 `tools/player_reel/*` 與 `scripts/build_player_reel.py`（含 Fast/Showcase 雙模式、Lower-Third、9:16、Loudnorm、章節與報告輸出） | 執行 `pytest tests/test_player_reel_e2e.py` 全數通過 |
| **M2：索引管線（P1）** | 完成 `scripts/build_highlights_index.py`（清洗名冊、產出 public/private 雙 JSON、無法匹配警告報告） | 執行 `pytest tests/test_roster_and_catalog.py`，驗證 `public/data/highlights_index.json` 體積與 Schema |
| **M3：看板整合（P2）** | 完成儀表板播放圖示、側邊 YouTube IFrame 跨場連播抽屜、精華挑片車與 `reel_recipe.json` 匯出 | 前端 build 零錯誤、亮暗色主題視覺正常、缺索引檔時無報錯 |
| **M4：YT 章節（P3）** | 完成 `scripts/sync_yt_chapters.py`（10 秒合併驗證、標記區塊替換、每日配額上限與狀態檔） | 執行 `pytest tests/test_chapters_validator.py` 與 `--dry-run` 驗證 |

### 6.1 強制撰寫的離線合成測試（`tests/test_player_reel_e2e.py`）
為確保 AGY 在**無 Google Drive 連線與無真實比賽原片**環境下仍能 100% 驗證核心引擎，必須使用 FFmpeg 動態生成以下 **5 種極端異質測試切片** 並執行完整串接驗收：
1. `clip_normal_1080p60.mp4`：`1920x1080`, `60fps`, `yuv420p`, `aac 48000Hz stereo`, `12s`
2. `clip_old_720p30.mp4`：`1280x720`, `30fps`, `aac 44100Hz mono`, `11s`（模擬舊賽不同畫質與取樣率）
3. `clip_silent_no_audio.mp4`：`1920x1080`, `60fps`, **無音軌**, `10s`（模擬靜音片段）
4. `clip_short_6s.mp4`：`1920x1080`, `60fps`, `6s`（驗證輸出章節的 10 秒防呆合併）
5. `clip_corrupted.mp4`：毀損假檔（驗證優雅跳過並寫入 `report.json` 的 `skipped_clips`，不中斷整支產出）

測試必須自動以 `ffprobe` 斷言最終成品：
- `fast` 模式與 `showcase` 模式（`16:9` 及 `9:16`）皆成功產出可播放 MP4。
- 成品具備有效視訊與音訊雙軌、符合 `CANONICAL_SPEC`、具有 `faststart`、且總片長與 `report.json` 誤差 `< 0.5 秒`。
- 生成的 `.chapters.txt` 通過嚴格 YouTube 規則檢查（首行 `00:00`、遞增、每章含末章 $\ge 10$ 秒）。

---

## 7. 驗收標準（Acceptance Criteria）與風險對策

### 7.1 量化驗收指標
- **跨場個人精華產生器（P0）**：
  - `fast` 模式（20–30 支同規格切片、本地快取命中）：產出 1080p60 MP4 耗時 **$\le 30$ 秒**；含雲端首次下載與少數異質切片轉碼 **$\le 3$ 分鐘**。
  - 異質切片混剪（跨季解析度、fps、無音軌、HDR）**0 次崩潰、0 處影音不同步**。
  - 同時支援 CLI 篩選與網頁匯出 `reel_recipe.json`，並自動產出配套 `.chapters.txt` 與 `.report.json`。
- **索引與儀表板整合（P1 & P2）**：
  - `public/data/highlights_index.json` 不含任何 Drive 內部路徑，百場規模壓縮前 **$\le 500$ KB**（gzip $\le 100$ KB）。
  - 支援 **$\ge 95\%$** 已剪輯場次的逐打席／單場直達播放，且跨場 Virtual Playlist 可自動連播切換。
- **YouTube 章節自動化（P3）**：
  - 新上架精華片 **100%** 產出符合 10 秒門檻的合法章節，儀表板直達跳轉誤差 **$< 1$ 秒**。

### 7.2 風險控管與回滾策略
| 風險項目 | 防護機制 | 回滾對策 |
| :--- | :--- | :--- |
| **同音異字、綽號、歷年換背號** | `build_highlights_index.py` 強制經 `roster_mapping.yaml` 清洗；未匹配者輸出 `unmatched_names.csv` 並拒絕靜默丟棄。 | 補齊 YAML 後重跑索引腳本即可全量修正，無需重新剪片。 |
| **跨季異質編碼／HDR／無音軌** | `probe.py` 嚴格指紋檢查 ＋ 單段標準化快取（含 HDR→SDR 與靜音補軌），禁止盲目 `-c copy`。 | 透過 `--mode showcase` 或清除 `.cache/player_reel/normalized` 強制全量標準化重算。 |
| **YouTube 章節因短切片靜默失效** | `chapters.py` 強制執行 $\ge 10$ 秒合併規則與首行 `00:00` 校驗。 | 說明欄採固定區塊標記，隨時可重新覆寫修復而不損壞原說明文。 |
| **靜態看板因缺少索引檔白屏** | 前端 fetch 包裝完整錯誤邊界，失敗時自動隱藏影音 UI 元件。 | 移除 `public/data/highlights_index.json` 或關閉功能旗標即瞬間回滾至 v2 行為。 |