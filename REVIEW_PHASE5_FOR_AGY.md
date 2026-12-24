# Phase 5 (v3.1) 實作計畫架構審核與修訂指令（給 Agy）

> **審核角色**：Principal Software Architect  
> **審核對象**：`IMPLEMENTATION_PLAN_PLAYER_REEL.md`（2026-12-23 版）  
> **審核結論**：**有條件通過（Conditional Approve）**——整體技術脈絡扎實、倉庫實測對齊度極高、公私資料分流意識正確；但存在 **3 項會導致實作受阻或線上資料倒退的 Blocker 級缺陷** 與 **6 項高風險工程地雷**，**必須先修訂計畫並鎖定介面契約後再開始寫碼**。

---

## 0. 執行摘要：Agy 開工前必改清單（Action Items）

| 優先級 | 編號 | 問題摘要 | 必須執行的修訂動作 |
| :--- | :--- | :--- | :--- |
| **P0 Blocker** | **B-1** | **里程碑依賴倒置**：M1（精華產生器）排在 M2（索引管線）前，但 M1 高度依賴 M2 產出的 `private_clip_catalog.json` | 調整實作順序為 **M0（契約與名冊）→ M1（雙索引與時長清單）→ M2（精華產生器）→ M3（前端）→ M4（YT 章節）**，或於 Phase 1 同步交付 M1+M2 最小閉環 |
| **P0 Blocker** | **B-2** | **CI 離線重建覆蓋本地精準秒數**：`segment_durations_cache.json` 被 `.gitignore`，導致 GitHub Actions 執行 `--offline-public-only` 時遺失實測秒數，將 `highlights_index.json` 覆蓋為失準時間軸 | 新增可進 Git 的純數值側車檔 `data/segment_durations_manifest.json`（僅含 `match_id/segment_key -> duration_s`，零路徑、零個資），確保本機與 CI 產出 **100% 位元一致** |
| **P0 Blocker** | **B-3** | **`clip_id` 缺乏不可變契約**：`reel_recipe.json` 與挑片車皆引用 `clip_id`，但計畫未定義確定性公式，重建索引恐導致舊配方錯位 | 鎖定確定性公式 `{match_id}_PA{pa_index:02d}`（同 PA 換代打附 `_B{batter_seq}`），寫入契約測試 |
| **P1 High** | **H-1** | **FFmpeg `-c copy` A/V 漂移與關鍵影格裁切誤差**：僅比對解析度/FPS 無法防堵 `tbn`（`video_track_timescale`）與視音軌長度差累積漂移；`multi_pa_slice` 用 `-c copy` 裁切會偏移 2–5 秒 | 強制統一 `video_track_timescale`、視音軌等長修剪、補齊硬體編碼器 rate-control 對應表、`multi_pa_slice` 採 frame-accurate 轉碼裁切 |
| **P1 High** | **H-2** | **YouTube IFrame 行動端（iOS Safari / LINE）自動播放阻擋與 `endSeconds` 競態**：球隊家長高度使用手機觀看，非手勢觸發之跨場連播會被 WebKit 攔截；同片切換重載畫面閃爍 | 強制 `playsinline: 1`、以 JS 時間守衛取代單靠 `endSeconds`、同 `yt_id` 改走 `seekTo`、實作自動播放遭拒降級提示與 `onError` 熔斷器 |
| **P1 High** | **H-3** | **挑片車混放多球員切片與 `ReelRecipe` 單一 `player_uid` 衝突**＋重新整理即遺失狀態 | `ReelRecipe` 支援 `scope: "player" | "mixed"`（`player_uid: string | null`），挑片車加入版本化 `localStorage` 持久化與跨 Shell 安全引號 CLI 指令 |
| **P1 High** | **H-4** | **YouTube API `<` `>` 字元 HTTP 400、既有手動時間戳衝突與未批次查詢**：`snippet.description` 含 `<` `>` 會報 400 並白扣配額；單筆 `videos.list` 浪費呼叫 | `chapters.py` 清洗 `<` `>` 並支援 `>=1hr` `H:MM:SS` 格式、偵測既有手動時間戳安全跳過、`videos.list` 採 50 筆批次查詢並校驗實片總長 |
| **P1 High** | **H-5** | **未成年球員隱私防線不足**：`2015-11` 代表 U10/U12 國小學童，需防範本機 `roster_mapping.local.yaml` 真名外洩與私有檔誤提交 | 新增公開產物「反向黑名單掃描（比對 local 真名）」與 CI `git ls-files` 私有檔案稽核閘道 |
| **P2 Medium** | **M-1** | **Right-Sizing 過度設計**：Phase 1 同時做 3 種 Storage Backend、4 種硬體編碼器與強制 720p30→1080p60 升頻，維運成本高且無實質畫質增益 | Phase 1 限縮為 `LocalMount` + `Rclone`、`libx264` 穩定預設（Phase 2 再加 `--hwaccel`）、`showcase` 預設 **`1080p30`** |

---

## 1. 需求與約束對齊、預設假設與四項確認裁決

### 1.1 功能性與非功能性約束盤點

- **功能性目標**：建立「影音雙索引 → 靜態看板跨場連播與挑片車 → 本地轉播級個人精華產出 → YouTube 逐打席章節同步」全閉環，且既有五大分頁與 `player-clips.json` 零回歸。
- **非功能性約束（NFR）**：
  - **流量與承載**：GitHub Pages 純靜態託管（無後端、無資料庫伺服器），主要使用者為教練、球員與家長（**高度集中於 iOS Safari / Android Chrome / LINE 內建瀏覽器**）。
  - **資料規模**：目前 97 場比賽、92 支賽事精華、268 位球員；推估 3 年內累積約 250–400 場、約 6,000–12,000 支單打席切片。
  - **延遲與體積**：`web/public/data/highlights_index.json` 未壓縮 `<= 500 KB`（gzip `<= 100 KB`），不可阻塞 `pirates.json` 首次渲染（FCP/LCP 零退化）。
  - **預算上限**：零月費（沿用 GitHub Pages + GitHub Actions 免費額度 + YouTube Data API v3 免費配額 + 本機算力）。
  - **團隊與維運**：1 位主要開發者兼維運者（搭配 AI Agent 開發），架構必須高內聚、易除錯、低心智負擔。
  - **隱私合規（P0 紅線）**：目標族群為未成年少棒選手，所有公開檔案、YouTube 說明欄與 Git 歷史**零容忍洩漏真實姓名與雲端內部路徑**。

### 1.2 明確預設假設（Assumptions）

1. **A1（執行環境）**：本地精華剪輯（M2）主要於 Windows 開發機執行（具 `G:\` Google Drive 掛載與 `rclone`），不需在 GitHub Actions 雲端跑影片轉碼。
2. **A2（使用者裝置）**：超過 60% 前端觀看流量來自手機瀏覽器（含 iOS Safari 與 LINE WebView），非僅限桌面 Chrome。
3. **A3（成長規模）**：未來 2–3 年場次數上限在 400 場內，單一靜態 JSON 搭配短鍵壓縮仍在 500 KB 警戒線邊緣內（超過時再按球季分片）。
4. **A4（頻道權限）**：上傳賽事精華的 YouTube 品牌帳戶已啟用 YouTube Studio「進階功能（Advanced Features）」，否則手動時間戳不會轉為進度條章節。
5. **A5（影片長度上限）**：單場賽事精華多落在 5–30 分鐘；但跨場年度個人精華或長賽精華可能超過 60 分鐘。

### 1.3 針對原計畫「第三節：待使用者確認事項」的架構裁決建議

| 確認事項 | 原計畫提案 | 架構師建議裁決（供 Agy 預設採用，除非專案負責人覆寫） |
| :--- | :--- | :--- |
| **確認 1：`--mode fast` 與 `showcase` 規格** | `fast` 同規格 720p30 `-c copy`；`showcase` 預設 1080p60 | **修正採用**：`fast` 同規格 `-c copy` 必須通過**強化指紋檢查**（含 `tbn` 與 `|dur_v - dur_a| <= 50ms`），不通過則僅轉碼異常片段或整組標準化。`showcase` 預設改為 **`1080p30`**（多數來源為 720p30，強升 60fps 徒增 2 倍編碼時間無真實流暢度增益），保留 `--fps 60` 選配。 |
| **確認 2：公開隱私預設** | Git 與公開產物一律遮罩名；私用版靠 `.gitignore` 的 `roster_mapping.local.yaml` + `--display-name local` | **完全支持並加嚴**：新增產出前反向掃描（禁止 `local.yaml` 真名出現在公開 JSON / YouTube 章節）與 CI `git ls-files` 防呆檢查。 |
| **確認 3：`highlights_index.json` 與 `player-clips.json` 分工** | 優先索引 `highlight_videos`，缺漏回退 `raw`，保留 `player-clips.json` | **支持並補強契約**：兩者長期並存易生資料漂移，必須明確定義 `highlights_index.json` 僅服務「跨場連播抽屜與挑片車」，兩者共享同一 `match_id` 與 `player_uid` 主鍵；並在 `build_highlights_index.py` 加入與既有 `player-clips.json` 的覆蓋率交叉檢核報告。 |
| **確認 4：P3 歷史回填與狀態檔進 Git** | 僅更新我方 `highlight_videos`，`yt_chapter_backfill_state.json` 進 Git | **有條件支持**：限我方頻道極為正確；但需明確規範**單一寫入責任**（避免本機與 CI 同時改同一狀態檔爆衝突），並善用 2026 年 6 月後 YouTube API 三配額桶機制與 50 筆批次 `videos.list` 查詢。 |

---

## 2. 務實選型與 ADR（架構決策紀錄）多方案對比

### ADR-01：跨環境切片時長來源與 CI 離線重建策略（解決 Blocker B-2）

| 評估維度 | 方案 A（原計畫）：`segment_durations_cache.json` 進 `.gitignore` + CI 離線重建 | 方案 B（推薦）：進 Git 的 `data/segment_durations_manifest.json` 側車檔 | 方案 C：將實測秒數直接回寫進 `data/pirates.db` 或 `gemini_manifests/*.json` |
| :--- | :--- | :--- | :--- |
| **開發成本** | 低 | **低**（僅需將純數值字典拆出存檔，格式穩定排序） | 中（需修改既有 DB schema 或既有 manifest 結構，違反零回歸原則） |
| **維運複雜度** | 高（CI 每次執行都會覆蓋本機算好的精準 `t/d`，造成 Git diff 震盪） | **低**（本機跑完 `build_highlights_index.py` 後連同側車檔提交，CI 直接重用） | 中（污染既有上游資料表與管線契約） |
| **擴展上限** | 差（資料不一致） | **高**（400 場 × 30 段僅 ~120 KB 純 JSON） | 高 |
| **鎖定風險** | 無 | **無**（標準 JSON） | 中（耦合既有 `clips_pipeline`） |
| **主要取捨** | 實作最懶但會破壞時間軸精準度 | 需多納管一個小型純數值 JSON 檔 | 破壞「絕不修改既有 DB schema」紅線 |

- **推薦方案**：**方案 B**。
- **關鍵理由**：完全遵守零回歸原則（不動 `pirates.db` 與 `gemini_manifests`），同時徹底根治本機與 GitHub Actions 產出不一致的 Blocker；檔案僅含 `{match_id: {segment_key: {duration_s, source_sha_prefix}}}`，絕不含任何路徑或個資。
- **未來升級觸發門檻**：當場次超過 **1,000 場** 或側車 JSON 超過 **1 MB** 時，升級為寫入獨立 SQLite 輔助表或按球季拆檔（`segment_durations_2026.json`）。

---

### ADR-02：FFmpeg 剪輯轉碼與硬體加速策略（Right-Sizing）

| 評估維度 | 方案 A（原計畫）：Phase 1 即全上 4 種硬體編碼器 + 單 pass `loudnorm` + 1080p60 | 方案 B（推薦）：Phase 1 `libx264` + 1080p30 + 2-pass `loudnorm`；Phase 2 選配 `--hwaccel` | 方案 C：全程 `concat` filter 單一巨型 filtergraph 重編所有片段 |
| :--- | :--- | :--- | :--- |
| **開發成本** | 高（NVENC/QSV/AMF/VT 各自不同 rate-control 參數與 session 上限坑極多） | **低**（單一成熟編碼管線，跨 Windows/macOS/Linux 零差異） | 中（filtergraph 超過 25 段易爆記憶體與指令行長度上限） |
| **維運複雜度** | 高（驅動更新即可能導致編碼失敗或畫質劣化） | **極低**（`libx264` 是跨裝置播放相容性黃金標準） | 中（難以利用單段快取，每次重編整支） |
| **擴展上限** | 轉碼最快，但除錯時間遠超省下的數十秒 | 單支 90s 精華編碼約 15–30s，加上單段快取二次重組僅 <2s | 片段 >30 支時速度與記憶體皆崩潰 |
| **鎖定風險** | 綁定特定顯卡與驅動版本 | **零** | 零 |
| **主要取捨** | 初期速度略快，但引入極高失敗率與相容性風險 | 初次轉碼多花 ~15 秒，換取 100% 穩定與 QuickTime/Safari/YT 相容 | 放棄分段快取優勢 |

- **推薦方案**：**方案 B**。
- **關鍵理由**：個人精華為本機離線批次產出（非即時串流），90 秒 1080p30 以 `libx264 -preset fast -crf 20` 僅需數十秒，且「單段正規化快取 + 統一 `tbn` 後 `-c copy`」已讓微調重跑接近秒級完成。
- **未來升級觸發門檻**：當單次批次產出超過 **10 支以上** 或單支精華超過 **15 分鐘** 且 CPU 轉碼耗時 `> 5 分鐘` 時，於 Phase 2 啟用 `--hwaccel auto`（限 `nvenc`/`videotoolbox`，強制實測並保留 `libx264` 自動回退）。

---

### ADR-03：YouTube IFrame 跨場連播切段控制機制

| 評估維度 | 方案 A（原計畫）：每球一律 `loadVideoById({startSeconds, endSeconds})` + 監聽 `ENDED` | 方案 B（推薦）：跨片 `loadVideoById({startSeconds})` + 同片 `seekTo` + JS 250ms 進度守衛（`endSeconds` 僅作 +1s 備援） | 方案 C：純開啟外部 YouTube 連結，不內嵌連播 |
| :--- | :--- | :--- | :--- |
| **開發成本** | 低 | **中低**（多約 40 行狀態機與計時器程式碼） | 極低 |
| **維運複雜度** | 中（需處理 `ENDED` 連發與同片重載卡頓） | **低**（狀態轉移集中於明確 FSM，不依賴 YT 內部不穩定的 `endSeconds` 狀態殘留） | 極低 |
| **使用者體驗** | 同場連續看 4 個打席會反覆黑屏緩衝；iOS 易卡死 | **最佳**（同場秒跳零閃爍、支援小數秒精度、明確處理手動暫停/拖曳與 iOS 手勢降級） | 差（喪失跨場連播核心價值） |
| **鎖定風險** | 依賴 YouTube IFrame API | 依賴 YouTube IFrame API（保留外開原連結 fallback） | 低 |
| **主要取捨** | 實作較簡但實戰體感與邊界 Bug 多 | 需妥善清理 timer 與處理手動拖曳邊界 | 犧牲產品體驗 |

- **推薦方案**：**方案 B**。
- **關鍵理由**：解決 YouTube IFrame API 兩大已知痛點：① 同 `videoId` 反覆呼叫 `loadVideoById` 造成重新緩衝與丟失行動端連續播放；② `endSeconds` 在 `seekTo` 後殘留與 `ENDED` 重複觸發。搭配 `playsinline: 1` 與自動播放遭拒降級提示，確保 iPhone 家長族群體驗順暢。
- **未來升級觸發門檻**：若未來轉為自建 HLS/R2 串流託管（脫離 YouTube 廣告與內嵌限制），抽換 `youtube-player.ts` 實作同一 `PlaybackAdapter` 介面即可。

---

### ADR-04：儲存後端分階段導入（Right-Sizing）

| 評估維度 | 方案 A（原計畫）：Phase 1 一次實作 `LocalMount` + `Rclone` + `GDriveAPI` | 方案 B（推薦）：保留 `ClipStorageBackend` 介面，Phase 1 實作 `LocalMount` + `Rclone`，`GDriveAPI` 延至 Phase 3 |
| :--- | :--- | :--- |
| **開發成本** | 高（`GDriveAPI` 需處理分塊續傳、Drive OAuth 過期刷新、folder 路徑轉 `file_id` 遞迴查詢） | **低**（本機已具備 `G:\` 全 97 場與 `rclone 1.76.0`，兩者合計 <120 行） |
| **維運複雜度** | 中高（維護兩套 Drive 存取邏輯） | **低** |
| **擴展上限** | 支援無 rclone 之容器環境 | 覆蓋 100% 現有 Windows/macOS 本地開發與剪輯場景 |
| **鎖定風險** | 無 | 無（抽象介面已預留） |
| **主要取捨** | 過早投入低機率使用場景的 OAuth 下載維護 | 僅限無掛載且無法安裝 rclone 之環境才需補實作 |

- **推薦方案**：**方案 B**。
- **未來升級觸發門檻**：當確定需在**無本機掛載且不可裝 rclone 的雲端 Worker**（例如 Serverless 剪片服務）執行 M2 時，才補上 `GDriveAPIBackend`。

---

## 3. 修正後架構藍圖、流程時序與強制介面契約

### 3.1 修正後實作與資料依賴流（解決 B-1 & B-2）

```mermaid
flowchart TD
    subgraph M0["M0: 契約與基礎設定 (先鎖定)"]
        Models["tools/player_reel/models.py<br/>ClipId 契約 + ReelRecipe v1.1"]
        Roster["config/roster_mapping.yaml<br/>+ reel_presets.yaml + player_reels.yaml"]
    end

    subgraph M1["M1 (原M2): 雙索引與時長側車管線"]
        Builder["scripts/build_highlights_index.py"]
        DurManifest["data/segment_durations_manifest.json<br/>(純數值時長側車，進 Git！)"]
        PubIdx["web/public/data/highlights_index.json<br/>(<=500KB，零個資/零路徑，進 Git)"]
        PrivCat["data/private_clip_catalog.json<br/>(4種切片定位，.gitignore)"]
        PrivacyGate["Privacy & Size Gate<br/>(反向掃描 local 真名 + 體積斷言)"]
    end

    subgraph M2["M2 (原M1): 跨場精華產生器 (消費真實 Catalog)"]
        Storage["storage.py (LocalMount / Rclone)<br/>原子快取 + Frame-accurate Multi-PA 裁切"]
        Media["probe.py + transcoder.py + graphics.py<br/>統一 tbn / 視音等長 / 2-pass loudnorm / Pillow PNG"]
        Assembler["assembler.py + chapters.py<br/>Atomic Output + ffprobe 最終驗收"]
    end

    subgraph M3["M3: SPA 戰情聯動與挑片車 (web/)"]
        Store["highlights-store.ts + localStorage 持久化"]
        Player["youtube-player.ts (FSM + 250ms 守衛 + iOS 降級)"]
        Drawer["highlight-drawer.ts (&lt;dialog&gt; close 事件同步暫停)"]
        Cart["reel-cart.ts (player/mixed scope + 安全 CLI 指令)"]
    end

    subgraph M4["M4: YouTube 章節同步 (批次 Read + 安全 Write)"]
        BatchCheck["videos.list 50筆批次讀取 + 片長校驗"]
        ChapGuard["chapters.py (&lt;&gt; 清洗 + 手動時間戳偵測 + &gt;=1h 格式)"]
        Sync["sync_yt_chapters.py + highlights_sync.py<br/>單一寫入責任 + 403 quotaExceeded 即停"]
    end

    M0 --> M1
    Builder --> DurManifest
    DurManifest -. "CI --offline-public-only 重用" .-> Builder
    Builder --> PrivacyGate
    PrivacyGate --> PubIdx
    Builder --> PrivCat

    PrivCat --> M2
    PubIdx --> M3
    Cart -. "下載 reel_recipe.json" .-> M2
    PrivCat --> M4
    DurManifest --> M4
```

### 3.2 YouTube IFrame 跨場連播有限狀態機（FSM，供 `youtube-player.ts` 實作）

```mermaid
stateDiagram-v2
    [*] --> IDLE
    IDLE --> LOADING_API : 開啟抽屜並播放佇列
    LOADING_API --> LOADING_CLIP : API Ready
    LOADING_API --> FALLBACK_LINK : 載入逾時(>8s) / 離線

    LOADING_CLIP --> PLAYING : YT.PLAYING (啟動 250ms 守衛)
    LOADING_CLIP --> AUTOPLAY_BLOCKED : >1.8s 停在 CUED/UNSTARTED (iOS Safari)
    LOADING_CLIP --> CLIP_ERROR : YT onError (100/101/150)

    AUTOPLAY_BLOCKED --> PLAYING : 使用者手動點擊播放器 / 點擊「繼續播放」
    PLAYING --> PAUSED : 使用者暫停 / 抽屜觸發 native close 事件
    PAUSED --> PLAYING : 使用者繼續播放

    PLAYING --> ADVANCING : currentTime >= clipEnd - 0.1s (且 autoAdvance=ON)
    PLAYING --> QUEUE_DONE : 最後一球結束
    CLIP_ERROR --> ADVANCING : 連續錯誤 < 3 (標記不可播並跳下一球)
    CLIP_ERROR --> CIRCUIT_OPEN : 連續錯誤 >= 3 (停止自動跳轉，顯示外開連結)

    ADVANCING --> LOADING_CLIP : 跨影片(loadVideoById) 或 同影片(seekTo)
    PAUSED --> IDLE : 關閉抽屜 (清除 timer，保留索引)
```

### 3.3 強制鎖定的核心介面契約（Schema Contracts）

#### 契約 1：不可變 `clip_id` 格式（解決 B-3）
```text
標準格式：{match_id}_PA{pa_index:02d}
例外處理：若同一 PA 發生打席中更換代打（同 match_id + pa_index 有多筆 event），
          附掛出場序後綴：{match_id}_PA{pa_index:02d}_B{seq}
禁用項目：嚴禁使用 SQLite AUTOINCREMENT id、陣列流水號或中文姓名作為 clip_id。
```

#### 契約 2：公開時長側車檔 `data/segment_durations_manifest.json`（進 Git，解決 B-2）
```json
{
  "schema_version": "1.0",
  "updated_at": "2026-12-23T16:00:00Z",
  "games": {
    "20260315_u10_game1": {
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
> **驗證規則**：`segments` 的鍵名僅允許**相對檔名（basename）**，禁止出現 `G:\`、`C:\`、`gdrive:` 或任何使用者目錄路徑。`--offline-public-only` 模式直接讀取此檔計算 `t` 與 `d`；若某場缺漏此檔紀錄，才退回 manifest 估算並標記 `timing_confidence: "estimated"`。

#### 契約 3：`reel_recipe.json` v1.1（修正 H-3 多球員挑片車衝突）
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
    "20260315_u10_game1_PA02",
    "20260322_u10_game3_PA05"
  ]
}
```
- **相容與規則**：
  - `tools/player_reel/models.py` 同時相容 `schema_version: "1.0"` 與 `"1.1"`，並支援 `player_id` 作為 `player_uid` 別名。
  - 當挑片車內切片全屬同一球員 → `scope: "player"`, `player_uid: "<uid>"`；當跨球員混選（例如從 `opponents` 頁挑整場團隊精華）→ `scope: "mixed"`, `player_uid: null`，M2 片頭自動切換為**團隊/精選合輯版型**。

#### 契約 4：推薦專案目錄增量（補齊遺漏模組）
```text
config/
  roster_mapping.yaml              # 公開安全名冊（僅遮罩名，進 Git）
  roster_mapping.local.yaml        # 本機私用真名覆寫（.gitignore，嚴禁進 Git）
  player_reels.yaml                # 年度成片登記（進 Git）
  reel_presets.yaml                # 色票/字體/片頭參數（含 template_version 供快取鍵用）
data/
  segment_durations_manifest.json  # [NEW] 純數值實測片長側車（進 Git）
  yt_chapter_backfill_state.json   # YT 章節冪等狀態檔（進 Git，鍵名強制排序）
  private_clip_catalog.json        # 私有切片定位總表（.gitignore）
tools/player_reel/
  models.py                        # Pydantic v2 契約 + clip_id 生成器
  roster.py                        # 同名消歧 + 反向隱私檢查詞表
  catalog.py                       # 查詢/排序/Recipe 讀寫
  storage.py                       # LocalMount + Rclone + Frame-accurate 抽段 + 原子快取
  probe.py                         # 強化指紋（含 tbn、視音長度差、SAR、volumedetect）
  transcoder.py                    # libx264 預設 + 2-pass loudnorm + BGM 混音（normalize=0）
  graphics.py                      # Pillow PNG（片頭/Lower-Third/片尾，支援 player & mixed 版型）
  chapters.py                      # >=10s 合併 + >=1h 格式 + <> 清洗 + 手動時間戳防撞
  assembler.py                     # Fast / Showcase 雙軌組裝 + Atomic write + 最終驗收
  logging_utils.py                 # [NEW] 結構化 JSONL 執行紀錄與摘要指標
scripts/
  build_highlights_index.py        # 雙索引 + 隱私體積閘道 + 覆蓋率報告
  build_player_reel.py             # CLI 入口（exit code: 0成功 / 2部分跳過 / 1致命錯誤）
  sync_yt_chapters.py              # 50 筆批次 list + RMW + 403 即停
  check_privacy_hygiene.py         # [NEW] CI / pre-push 隱私與 gitignore 稽核腳本
```

---

## 4. 失效模式、邊界防禦與維運設計（Failure Modes & Ops）

### 4.1 核心失效模式防禦矩陣

| 模組 | 失效模式 / 風險 | 具體防禦機制（Agy 必須實作） |
| :--- | :--- | :--- |
| **M2 FFmpeg Fast Concat** | `tbn`（`video_track_timescale`）不一致或單片視音軌長度差（`20–100ms`）在多片 `-c copy` 後累積為明顯影音不同步 | `probe.py` 強化 `is_fast_concat_compatible()`：除既有欄位外，必檢 `video_time_base`、`sar`、`codec_tag_string == "avc1"`、`|video_duration - audio_duration| <= 0.05s`、`abs(start_time) <= 0.05s`。不合規片段強制進標準化轉碼（統一 `-video_track_timescale 30000`、`aresample=async=1:first_pts=0,apad` 並 `-t <exact_video_dur>`）。 |
| **M2 Multi-PA 裁切** | 對 `PA_01-PA_03.mp4` 或 `uploaded/<folder>.mp4` 使用 `-c copy` 裁切會對齊到前一個 GOP 關鍵影格，造成開頭混入上一棒畫面或時間戳負值 | `multi_pa_slice` 與 `whole_game_slice` 抽取至 `.cache/player_reel/raw/` 時，**強制 frame-accurate 轉碼裁切**（`-ss` 精準定位 + `-avoid_negative_ts make_zero`），絕不使用 `-c copy` 粗裁。 |
| **M2 靜音與 BGM 混音** | ① 具有音軌但全段靜音（`< -60 LUFS`）套 `loudnorm` 放大底噪；② `amix` 預設將原音減半；③ BGM 混音重封裝遺失 `+faststart` | ① 先做輕量音量量測或 2-pass `loudnorm` 偵測 `input_i < -60` 時改走靜音標準化；② BGM 使用 `amix=inputs=2:duration=first:dropout_transition=2:normalize=0` + `bgm volume=0.15` + `alimiter`；③ 最後一道封裝強制補 `-movflags +faststart`。 |
| **M2 程序卡死與半寫毀損檔** | `ffmpeg` / `ffprobe` / `rclone` 讀壞檔或掛載盤卡死；Ctrl+C 中斷留下殘缺快取檔，導致後續重複讀到壞快取 | 所有 `subprocess.run` 強制帶 `timeout`（`ffprobe: 30s`, `rclone: 180s`, `ffmpeg: 300s`）與 `stdin=subprocess.DEVNULL`；所有快取與輸出檔皆先寫入 `.<name>.tmp.<pid>`，通過 `ffprobe` 基本檢查後才以 `os.replace()` 原子替換；快取鍵納入 `(clip_id, src_size_mtime, spec_hash, template_version)`。 |
| **M1 實測時長 vs 上傳片長漂移** | 累加切片長度與實際上傳精華總長不符（如 `highlights_merge.py` 含片頭或接縫誤差），造成跳轉誤差 `> 1s` | 若本機存在 `uploaded/<folder>.mp4`，比對 `abs(sum(segments) - uploaded_duration)`；誤差 `> 2.0s` 時於報表發出 `DURATION_DRIFT_WARN` 並標記 `timing_confidence: "estimated"`。 |
| **M3 手機端 IFrame 自動播放攔截與壞片死循環** | iOS Safari 禁止非手勢觸發之有聲自動播放；若佇列中某影片被設為私人或禁嵌（Error `100/101/150`）導致連播卡死 | ① 必設 `playerVars: { playsinline: 1, rel: 0, origin: location.origin }`；② 跳轉後 1.8s 內未進入 `PLAYING/BUFFERING` 則顯示非侵入式「點擊播放器繼續下一球」提示；③ `onError` 標記失敗並自動跳下一球，但連續失敗達 **3 次** 啟動斷路器停止跳轉。 |
| **M3 `<dialog>` 關閉與相容性細節** | ① `Esc` 或點擊遮罩關閉後 YouTube 仍在背景發聲；② 新舊 Safari `closedby` 雙重觸發；③ WAI-ARIA Tabs 缺鍵盤導覽 | ① 監聽 `<dialog>` 原生 **`close` 事件** 統一暫停播放器並清除 250ms timer；② `closedby="any"` fallback 必加 `if (!('closedBy' in HTMLDialogElement.prototype))`（注意大寫 `B`） 且檢查 `event.target === dialog`；③ Tablist 補齊 `ArrowLeft/Right/Home/End` 與 roving `tabindex`。 |
| **M3 CLI 指令跨 Shell 注入** | 標題含空白/引號/特殊字元破壞 PowerShell 或 Bash 指令 | 下載檔名固定純 ASCII（`reel_recipe_YYYYMMDD_HHMMSS.json`），複製指令僅引用檔名路徑並附提示註解（例：`python scripts/build_player_reel.py --recipe "./reel_recipe_20261223_160500.json"`）。 |
| **M4 YouTube API 400/403 與配額耗盡** | ① 說明欄含 `<` 或 `>` 觸發 `HTTP 400` 且照扣配額；② 影片原本已有手動時間戳導致章節失效；③ `videos.list` 逐筆呼叫浪費額度；④ 錯把 `4xx` 拿去重試燒乾配額 | ① `chapters.py` 強制將 `<` `>` 替換為全形或移除，並支援 `>= 3600s` 全段統一 `H:MM:SS` 格式；② 偵測標記區塊外已存在 `0:00`/`00:00` 時預設跳過並記 warning（除非 `--overwrite-manual-timestamps`）；③ `videos.list(part="snippet,contentDetails")` 一次傳入最多 **50 個 ID**（僅花 1 unit） 並校驗 `last_chapter + 10s <= video_duration`；④ 僅重試 `429`/`5xx`，`400/403/404` 絕不重試，`quotaExceeded` 立即保存狀態中止。 |
| **M4 Git 狀態檔併發衝突** | 本機手動回填與 CI 自動上傳同時改動 `data/yt_chapter_backfill_state.json` | 明確規範：`sync_yt_chapters.py --mode backfill` 採**本機手動執行後立即 `git push`**；CI 僅由 `highlights_sync.py` 追加新上場次且寫檔時強制 `sort_keys=True, indent=2`；若遠端說明欄內容已等於目標章節，免 `update` 並補寫本地 state hash。 |

### 4.2 未成年球員隱私與安全邊界（P0 強制閘道）

新增 `scripts/check_privacy_hygiene.py`（納入本地測試與 GitHub Actions CI）：
1. **Git 追蹤黑名單斷言**：執行 `git ls-files`，若出現以下任一檔案直接 **FAIL**：
   - `data/private_clip_catalog.json`
   - `config/roster_mapping.local.yaml`
   - `outputs/reels/**`
   - `.cache/player_reel/**`
2. **公開檔案內容掃描**：掃描 `web/public/data/highlights_index.json`、`data/segment_durations_manifest.json`、`config/roster_mapping.yaml`、`data/yt_chapter_backfill_state.json`：
   - 禁止出現 `G:\`、`C:\`、`gdrive:`、`drive_file_id`、`coach_pitch_888`；
   - 若本機存在 `config/roster_mapping.local.yaml`，動態載入其中所有 `local_display_name` 與真實姓名 `aliases`，斷言**零筆命中**上述所有公開檔案與 `.chapters.txt`（除非使用者明確指定 `--display-name local` 輸出於本機 `outputs/reels/`）。

### 4.3 最低限度可觀測性設計（Observability）

- **結構化 Log 欄位（`outputs/reels/logs/run_<run_id>.jsonl`）**：
  `{ "ts", "run_id", "module", "stage", "clip_id", "match_id", "backend", "cache_hit", "encoder", "duration_ms", "status", "error_code", "detail" }`
- **每次建置必出核心指標（印於終端與 `.report.json` / GH Actions Step Summary）**：
  - 索引管線：`games_total`、`games_highlight_exact`、`games_raw_fallback`、`clips_matched`、`clips_unmatched`、`public_json_kb`、`public_json_gzip_kb`、`duration_drift_warnings`。
  - 剪輯引擎：`requested_clips`、`included_clips`、`skipped_clips`、`cache_hit_rate`、`total_encode_s`、`output_duration_s`、`duration_error_s`。
  - YT 同步：`videos_checked`、`videos_updated`、`videos_skipped_idempotent`、`videos_skipped_invalid_chapters`、`estimated_quota_units_used`。
- **告警與退出碼門檻**：
  - `public_json_kb > 500` 或隱私掃描失敗 → **Exit 1（阻斷 CI 提交）**。
  - `clips_unmatched > 0` 或 `duration_drift_warnings > 0` → 印出 GitHub Actions `::warning::` 標註，不阻斷但要求人工檢視 `unmatched_names.csv`。
  - 剪輯 `skipped_clips / requested_clips > 0.2` → 預設 **Exit 2（部分成功警示）**，避免產出嚴重缺漏的精華卻回報 0。

---

## 5. 修正後分階段演進路線（Phased Roadmap）

避免 5 個模組一次全部寫完才整合的高風險交付，要求 Agy 嚴格按以下 **3 階段閘道** 推進（前階段 DoD 未綠燈前，不得進入下一階段）：

### Phase 1：最小可行穩定閉環（MVP）—— `M0 + M1(雙索引) + M2(精華產生器核心)`
- **範疇**：
  - M0：盤點文件、設定檔、`models.py`（鎖定 `clip_id` 與 `ReelRecipe` v1.1）、`.gitignore`、`check_privacy_hygiene.py`。
  - M1：`scripts/build_highlights_index.py`（產出 `highlights_index.json` + `segment_durations_manifest.json` + `private_clip_catalog.json` + `unmatched_names.csv`）。
  - M2：`tools/player_reel/*`（先實作 `LocalMount` + `Rclone`、`libx264` + 1080p30 預設、`fast` 強化指紋檢核、`showcase` Pillow 圖卡 + 2-pass `loudnorm`、`chapters.py`）+ `scripts/build_player_reel.py`。
- **可落地的第一步（First Actionable Step）**：
  1. 依本審核報告更新 `IMPLEMENTATION_PLAN_PLAYER_REEL.md` 並請專案負責人確認 4 項決策；
  2. 建立 `tools/player_reel/models.py` 與 `config/roster_mapping.yaml`，先跑通 `build_highlights_index.py` 驗證真實 97 場覆蓋率、`highlights_index.json` 體積與 4 種切片結構解析率。
- **驗收標準（DoD）**：
  - 真實資料產出 `highlights_index.json <= 500 KB` 且 `check_privacy_hygiene.py` 全綠；
  - `tests/test_roster_and_catalog.py`、`tests/test_chapters_validator.py`、`tests/test_player_reel_e2e.py`（含 7 種異質/拆分/合併夾具 + **新增 20 片段連拼 A/V 同步漂移斷言**）全數通過；
  - 以真實 1 位球員產出 `fast` 與 `showcase (16:9 / 9:16)` 成品，本機播放確認影音零漂移、中文清晰、無真名外洩。

### Phase 2：前端聯動、強化容錯與自動化 —— `M3(SPA 跨場連播與挑片車) + M4(YT 章節同步) + CI 整合`
- **範疇**：
  - M3：`web/` 整合（`highlights-store.ts` 含 `localStorage`、FSM `youtube-player.ts` 含 iOS 降級與 `onError` 熔斷、`<dialog>` 抽屜、`reel-cart.ts` 支援 `player/mixed` scope、五大視圖整合）。
  - M4：`scripts/sync_yt_chapters.py`（50 筆批次 `videos.list` + RMW + `<>` 清洗 + 403 即停）與 `src/highlights_sync.py` 新片自動帶章節整合。
  - CI：更新 `.github/workflows/sync-highlights.yml`（執行 `--offline-public-only` 重用 `segment_durations_manifest.json` + 執行 `check_privacy_hygiene.py`）。
- **驗收標準（DoD）**：
  - `npm run typecheck && npm test && npm run build` 與 `modern-web-guidance legacy-scan ./web/src` 零錯誤；
  - 實測移除 `highlights_index.json` 時原站零報錯；實測 **桌面瀏覽器 + 手機行動端（或 DevTools 行動模擬）** 抽屜鍵盤操作、背景關閉即停音、同場與跨場切播、匯出 `reel_recipe.json` 並以複製指令於 PowerShell 直接跑通 `build_player_reel.py`；
  - 實測 `sync_yt_chapters.py --mode single` 上線 1 支測試影片，於 YouTube 公開頁面確認進度條章節生效，且二次執行為 0 `update` 冪等跳過；
  - 實測本機與 `--offline-public-only` 產出的 `highlights_index.json` 進行 `diff` 為 **0 差異**。

### Phase 3：規模化擴展與進階體驗（按需觸發，非 Phase 5 必做）
- **觸發條件與對應項目**：
  - 當單次編碼耗時 `> 5 分鐘` → `transcoder.py` 新增 `--hwaccel auto`（NVENC/VideoToolbox + 自動回退 `libx264`）。
  - 當需在無 rclone 之雲端容器執行剪片 → `storage.py` 補上 `GDriveAPIBackend`。
  - 當場次突破 **350–400 場** 導致 `highlights_index.json > 450 KB` → 改為按球季拆檔（`highlights_index_2026.json` + 輕量 manifest 索引），前端按需 lazy-load 歷史球季。
  - 快取清理命令 `scripts/build_player_reel.py --prune-cache --max-cache-gb 5`。

---

## 6. 限制、未知項與需核對項目（誠實標註）

1. **YouTube Data API v3 配額機制（已於 2026-12-23 核對官方最新規格）**：
   - 自 2026 年 6 月起，Google 將 YouTube Data API v3 調整為三配額桶：`videos.insert` 獨立 100 次/日、`search.list` 獨立 100 次/日、其餘端點共用 10,000 units/日（其中 `videos.list` = 1 unit、`videos.update` = 50 units），每日於 **太平洋時間午夜（PT 00:00）** 重置，且無效請求亦至少扣 1 unit。
   - **仍需核對專案實況**：請於 Google Cloud Console 確認本專案是否已通過合規審查（未審查專案 `videos.insert` 會鎖定為 private）及品牌帳戶是否已啟用 YouTube Studio「進階功能」（章節生效必要條件）。
2. **瀏覽器 Baseline 相容性（已於 2026-12-23 核對）**：
   - HTML Invoker Commands（`command`/`commandfor`）於 2025-12 成為 Baseline Newly available（Safari 26.2+）；`<dialog closedby="any">` 於 2026-12-14 剛成為 Baseline Newly available（Safari 27.3+，全球覆蓋率約 75.7%）。兩者均**尚未達 Widely available**，因此計畫中的 JS feature-detection fallback 為強制必要項，不可省略。
3. **待 Agy 實測確認之倉庫未知項（請於 Phase 1 前確認，勿假設）**：
   - `src/highlights_merge.py` 合併單場賽事精華時，是否會插入片頭片尾、轉場或重新編碼？這會直接影響 `highlights_index.json` 累計秒數 `t` 的基準偏移量（若有片頭秒數，需納入偏移公式）。
   - `data/pirates.db` 中是否存在「同一打席換代打」或「跨局數保留打席」紀錄，需於實作 `clip_id` 產生器前跑一條 SQL `GROUP BY match_id, pa_index HAVING COUNT(*) > 1` 驗證。
   - `web/index.html` 或部署環境是否設有嚴格 CSP（Content Security Policy）或 `Referrer-Policy: no-referrer`（注意：YouTube 內嵌在部分環境下若設 `no-referrer` 可能觸發 Error 153 / 播放限制，需核對既有設定）。
   - 本機 `ffmpeg 9.0.2-full_build` 與 `pydantic 2.14` / Python `3.14.5` 的特定濾鏡與套件互動（如 `zscale` + `tonemap` 參數相容性），需以 Phase 1 單元測試實跑確認。

---

## 7. 若預設假設與現況不符，架構需調整的項目

- **若假設 A1 不符（未來要在雲端 GitHub Actions 自動跑個人精華剪片）**：不可在 GitHub Actions 免費 runner 長時間拉檔與轉碼；需啟用 Phase 3 `GDriveAPIBackend` 並改用獨立自架 Runner 或雲端 Batch Job（如 Cloud Run Jobs）。
- **若假設 A2 不符（未來實測發現家長於 LINE WebView 內嵌 YouTube 體驗受限嚴重）**：需在抽屜內將「以 YouTube App 開啟此球（帶 `?t=` 參數）」提升為一級主按鈕，而非僅作為錯誤 fallback。
- **若假設 A3 不符（球季擴編或新增多支友隊，總場次快速超過 400 場）**：立即啟動 Phase 3 的「按球季分片索引（`highlights_index_<season>.json`）」，禁止放寬單檔 500 KB 上限以免拖垮手機端載入。
- **若假設 A4 不符（頻道尚未取得 YouTube 進階功能資格）**：M4 仍可先寫入時間戳（於說明欄作為可點擊藍字跳轉連結），但需將 DoD 從「進度條分段章節生效」調整為「說明欄時間戳可點擊跳轉」，待頻道認證通過後自動生效。

---

## 8. 增補至第七節的強制測試項目（給 Agy 補寫進測試檔）

1. **`tests/test_player_reel_e2e.py` 新增**：
   - `test_concat_20_clips_av_sync_drift`：以音軌與視軌相差 `60ms` 的合成夾具連拼 15–20 段，驗證最終成品視音軌總長度差 `< 0.1s`（防堵累積漂移）。
   - `test_multi_pa_frame_accurate_cut`：於合片中不同秒數放入不同純色畫面，驗證裁切出第 2 個打席首幀即為目標顏色（非前一個關鍵影格顏色）。
   - `test_silent_audio_track_skips_loudnorm` 與 `test_bgm_preserves_clip_volume_and_faststart`。
   - `test_atomic_cache_survives_corrupt_tmp`。
2. **`tests/test_roster_and_catalog.py` 新增**：
   - `test_clip_id_determinism_across_rebuilds`：亂序/新增場次後既有 `clip_id` 100% 不變。
   - `test_offline_ci_matches_local_index_bit_for_bit`：模擬 `--offline-public-only` 重用 `segment_durations_manifest.json`，斷言產出 JSON 與本地模式完全一致。
   - `test_privacy_hygiene_blocks_local_real_names`：注入模擬 `roster_mapping.local.yaml` 真名，驗證公開產物零洩漏。
3. **`tests/test_chapters_validator.py` 新增**：
   - `test_sanitizes_angle_brackets_and_over_one_hour_format`（驗證 `<` `>` 清洗與 `>= 3600s` `H:MM:SS`）。
   - `test_detects_existing_manual_timestamps_safely`。
   - `test_batch_videos_list_50_ids_per_call`（Mock 驗證 92 支影片僅耗 2 次 `videos.list` = 2 units）。
4. **`web/src/tests/highlights.test.ts` 新增**：
   - `localStorage` 挑片車持久化與失效 `clip_id` 清理測試。
   - 多球員混選匯出 `scope: "mixed"`、`player_uid: null` 測試。
   - 模擬 YouTube `onError` 連續 3 次觸發斷路器停止自動跳轉測試。
   - 模擬 `<dialog>` 原生 `close` 事件觸發 `player.pauseVideo()` 測試。