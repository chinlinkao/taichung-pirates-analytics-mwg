# 實作計畫：輕量版（純前端）剪輯車／播放佇列秒數微調

> 狀態：已實作完成（commit `1bd40da`，並延伸支援將 `clip_trims` 寫入 `ReelRecipe v1.1` 由 `build_player_reel.py` / `publish_player_reel.py` 執行後端獨立快取精準裁切與 `trim_warnings` 輸出；另於 `web/src/core/clipboard-copy.ts` 抽出共用 MWG `copy-button` 模組，並於 `player-reel.ts` 新增打擊「全壘打」篩選與「新到舊／舊到新」排序）。
> 原計畫範圍：純前端 `web/src/`，實際交付已同步涵蓋後端 `tools/player_reel/`、`scripts/` 與向下相容之 `ReelRecipe v1.1`（`clip_trims?` 選填欄位）。

---

## Goal Description

在影音抽屜（`web/src/components/highlight-drawer.ts`）的**播放佇列清單**與 **YouTube 播放器控制列**加入秒數微調介面，讓使用者可以：
1. 針對佇列中任一片段加減起點／終點秒數（`start_delta_s`、`end_delta_s`），並即時在內嵌 YouTube 播放器重播確認。
2. 觀看時直接用「**📍目前秒數設為起點 / 設為終點**」抓出精準時間點。
3. 在「播放佇列」與「精華剪輯車」分頁間共用微調狀態與預估片長，並透過 **「📋 複製微調清單」** 一鍵複製標準化回報文字（含 `clip_id`、場次、球員、起訖偏移與目標秒數），直接貼上以批次重切分段 MP4。

---

## User Review Required

> [!IMPORTANT]
> **輕量版（純前端）的明確邊界**
> - **網頁預覽**：會在目前載入的 YouTube 影片上直接依微調後的起訖秒數重播與停止（250ms 時間守衛同步生效）。
> - **整場精華往前外擴限制**：因不改動後端索引，若在「整場精華影片（`highlight_yt_id`）」上把起點往前提早（負值），播放器會往前播同支精華影片（可能看到前一段尾端，僅供估計需提早幾秒）。
> - **成片 MP4**：不會改寫 `ReelRecipe v1.1` 格式，匯出時會清楚提示「微調目前僅套用於網頁預覽」，並提供一鍵複製微調回報清單供後續重切。

---

## Open Questions

請確認以下 2 個小細節（其餘若無意見即可直接批准開工）：

1. **佇列清單內的快捷按鈕刻度**：
   - **(A) 推薦**：`[-5s] [-1s]  值  [+1s] [+5s]`（搭配播放器下方快捷條 `起點 [-2s] [-1s] [+1s]` ＋ `📍設為起點 / 設為終點`），桌面與手機都不爆版。
   - **(B)** `[-5s] [-2s] [-1s]  值  [+1s] [+2s]`（步進更多，但手機窄版需自動隱藏 `±5s`）。
2. **微調狀態清除時機**：
   - 點擊「清空剪輯車」時，建議**保留**佇列中的微調紀錄（另外在佇列提供「清除全部微調」與單球「還原預設」），避免誤清空後得重調；偏好保留，還是跟著剪輯車一起清空？

---

## Proposed Changes

### 1. 型別定義層

#### [MODIFY] `web/src/types/highlights.ts`
新增純前端微調型別（不改動既有 `HighlightClipEntry` 與 `ReelRecipeV11`）：

```ts
export interface ClipTrimSpec {
  /** 起點偏移秒數（負數＝提早開始，正數＝延後開始），範圍 [-30, 30] */
  start_delta_s: number;
  /** 終點偏移秒數（正數＝延後結束，負數＝提早結束），範圍 [-30, 30] */
  end_delta_s: number;
}

export interface EffectiveClipPlayback {
  videoId: string;
  startSec: number;
  durationSec: number;
  isTrimmed: boolean;
  trim: ClipTrimSpec;
}
```

---

### 2. 狀態管理與回報文字產生層

#### [MODIFY] `web/src/core/highlights-store.ts`
- 新增常數與持久化鍵：`REEL_CLIP_TRIMS_STORAGE_KEY = "pirates-reel-clip-trims-v1"`、`MIN_TRIM_DURATION_SEC = 1`、`MAX_TRIM_DELTA_SEC = 30`。
- 新增三個純函式（方便 Vitest 單元測試）：
  1. `clampClipTrim(clip: Pick<ResolvedHighlightClip, "t" | "d">, raw: Partial<ClipTrimSpec>): ClipTrimSpec`
     - 夾限 `start_delta_s`、`end_delta_s` 於 `[-30, 30]`（四捨五入至 `0.5s`）、確保 `clip.t + start_delta_s >= 0`、確保有效片長 `clip.d + end_delta_s - start_delta_s >= 1.0`。
  2. `resolveClipPlayback(clip: ResolvedHighlightClip, trim?: ClipTrimSpec | null): EffectiveClipPlayback`
     - 計算實際播放的 `videoId`、`startSec`、`durationSec` 與 `isTrimmed`。
  3. `formatTrimBadge(trim: ClipTrimSpec): string` 與 `formatTrimReportText(clips: readonly ResolvedHighlightClip[], getTrim: (id: string) => ClipTrimSpec | null): string`
     - 產出可直接貼上的標準化微調清單，例如：
       ```text
       微調片段：
       1. 2026-11-07 vs 種子棒球學校 · 2下 黃〇越 HR (clip_id: 42_PA27)｜起點 -4s、終點 +0s（原 6:18 長 0:19.5 → 調後 6:14 長 0:23.5）
       ```
- `HighlightsStore` 新增方法：
  - `getClipTrim(clipId: string): ClipTrimSpec | null`
  - `setClipTrim(clipId: string, trim: Partial<ClipTrimSpec>): ClipTrimSpec | null`（若歸零則自動刪除該 key）
  - `adjustClipTrim(clipId: string, delta: Partial<ClipTrimSpec>): ClipTrimSpec | null`
  - `resetClipTrim(clipId: string): void`
  - `clearAllTrims(): void`
  - `getTrimmedCount(): number`

---

### 3. 播放器引擎與邊看邊調工具列

#### [MODIFY] `web/src/components/youtube-player.ts`
- `HighlightPlayerEngineOptions` 新增可選回呼：
  - `resolvePlayback?: (clip: ResolvedHighlightClip) => EffectiveClipPlayback`
- `HighlightPlayerEngine` 調整：
  - `playClipAt(index)` 與 `startTimeGuard()` 全面改用 `resolvePlayback(clip)` 的 `startSec` 與 `durationSec`。
  - 新增 `replayCurrentClip(): void`（直接依最新 `resolvePlayback` 重新定位並播放目前這球，保留目前 `currentIndex`）。
  - 新增 `getCurrentTime(): number | null`（讀取 `adapter.getCurrentTime()` 供「目前秒數設為起點／終點」計算偏移量）。
- `createYoutubePlayerPanel` 調整：
  - 接收選項 `{ resolvePlayback, onAdjustCurrentTrim, onSetCurrentPoint, onResetCurrentTrim }`（維持向下相容，原本呼叫簽名不中斷）。
  - `nowPlaying` 狀態列與 `YouTube ↗` 外開連結同步顯示微調後的起點與徽章（例如 `（6:14，精準秒數 · 已微調 起-4s）`）。
  - 在既有 `controls` 下方新增單行**目前片段快調列（`.yt-trim-bar`）**：
    - `起點 [-2s] [-1s] [+1s]`（點擊經 `300ms` 防抖後自動取消自動連播並呼叫 `replayCurrentClip()`，避免調到一半跳去下一球）
    - `[📍設為起點]`、`[📍設為終點]`（依 `engine.getCurrentTime()` 回推 `start_delta_s` / `end_delta_s`）
    - `[↺ 還原]`（僅當目前這球有微調時啟用）

---

### 4. 播放佇列展開微調面板與剪輯車同步

#### [MODIFY] `web/src/components/highlight-drawer.ts`
- 維護 `expandedTrimIds = new Set<string>()`：確保每次點擊 `±1s` 觸發 `store.emit()` 重繪 `queueListEl` 時，**已展開的 `<details>` 不會被意外收合**，並盡量維持鍵盤焦點穩定。
- 在每條 `li.highlight-queue-item` 改為兩層結構（上方主資訊列 + 下方原生 `<details class="queue-trim-details">`）：
  - 遵循 MWG `accordion` 指南：**不設互斥 `name`**（允許同時展開多球對照）、**不在 `<summary>` 內放置標題元素**、透過 `toggle` 事件同步 `expandedTrimIds`。
  - `<summary>` 顯示 `✂️ 微調`（有微調時顯示 `✂️ 起-4s` 膠囊樣式）。
  - 展開區包含：
    - `起點` 步進組（`role="group"`、`aria-label="起點秒數微調"`）：`[-5s] [-1s]` ＋ 數值顯示（`role="status"`）＋ `[+1s] [+5s]`
    - `終點` 步進組（`role="group"`、`aria-label="終點秒數微調"`）：`[-5s] [-1s]` ＋ 數值顯示（`role="status"`）＋ `[+1s] [+5s]`
    - 摘要操作列：顯示調整後有效起訖與片長 ＋ `[↺ 還原]` ＋ `[▶ 試播這段]`（點擊跳至該球並暫時關閉自動連播以便專心檢視該段）
    - 依 `clampClipTrim` 邊界自動 `disabled` 無法再縮短的按鈕（例如有效片長已達 `1.0s` 或起點已達 `0s`）。
- 在佇列工具列新增「**📋 複製微調清單 (N)**」按鈕（僅 `N > 0` 時顯示，採 MWG `copy-button` 單一事件路徑＋外部 `role="status"` 提示）與「清除全部微調」按鈕。

#### [MODIFY] `web/src/components/reel-cart.ts`
- 剪輯車頂部「預估總長」與每列 meta 文字同步改用 `resolveClipPlayback(clip, store.getClipTrim(clip.clip_id))`，已微調項目顯示醒目微調徽章（如 `✂️ 起-4s`）。
- 當車內至少有 1 球含微調時，於匯出區顯示溫和提示橫幅 + **「📋 複製車內微調清單」** 按鈕（沿用既有 `copy-button` 委派架構，不重複註冊事件），提醒使用者微調目前僅套用於網頁預覽、成片需貼上微調清單重切。

---

### 5. 樣式與響應式

#### [MODIFY] `web/src/styles/components.css`
- 新增 `.highlight-queue-item-main`、`.queue-trim-details`、`.queue-trim-summary`、`.queue-trim-panel`、`.queue-trim-row`、`.queue-trim-stepper`、`.yt-trim-bar`、`.trim-badge` 樣式：
  - 使用既有的設計變數（`--color-surface`、`--color-accent`、`--color-border`、`--target-size`），完整相容亮／暗主題。
  - `<summary>` 自訂展開箭頭採 `list-style: none` + `::before` 旋轉，搭配 `prefers-reduced-motion` 保護與 `::details-content` 漸進增強動畫。
  - `@media (max-width: 640px)` 手機版讓步進群組與動作鈕自動換行、保留足夠點擊間距不誤觸。

---

### 6. 單元測試

#### [MODIFY] `web/src/tests/highlights.test.ts`
新增完整 Vitest 測試覆蓋：
1. `clampClipTrim` 與 `resolveClipPlayback`：正負偏移、最小片長 `1.0s` 夾限、起點不小於 `0`、`[-30, +30]` 上下限。
2. `HighlightsStore` trim CRUD：`setClipTrim`、`adjustClipTrim`、歸零自動移除、`localStorage` 持久化與重新載入還原、`formatTrimReportText` 格式驗證。
3. `HighlightPlayerEngine` 搭配 `resolvePlayback`：驗證 `playClipAt`、`replayCurrentClip` 與 `250ms` `TimeGuard` 皆精準以微調後的 `startSec` 與 `startSec + durationSec` 觸發跳轉與停止。

---

## Verification Plan

完成後嚴格執行 `AGENTS.md` 規定的全部前端強制驗證閘道：

### Automated Tests
```powershell
cd web; npm run typecheck; npm test; npm run build
npx.cmd modern-web-guidance@latest legacy-scan ./web/src
```
必須達成：`tsc --noEmit` 零錯誤、Vitest 全數通過、Vite 正式建置成功、`legacy-scan` 無新增不合規寫法。

### Manual Verification
1. 啟動 `cd web; npm run dev`，打開任一場次或球員精華抽屜。
2. 在「播放佇列」展開某球的 `✂️ 微調`，連按 `起點 -1s` / `終點 -5s`：確認 `<details>` 不會自動收合、片長即時更新、按「▶ 試播這段」會從新起點播放並在新終點停住。
3. 播放中點擊播放器下方的 `起點 -2s`、`📍設為起點`、`📍設為終點`：確認經防抖後自動重播且不會跳去下一球。
4. 切換至「精華剪輯車」分頁：確認微調徽章、總片長與「📋 複製微調清單」內容正確；重整網頁確認 `localStorage` 正確還原微調值。
5. 縮小視窗至 `375px` 手機寬度與切換深色模式：確認按鈕不爆版、不重疊、對比清晰。

---

### Modern Web Guidance
- **`accordion`**: Each queue item's trim controls use native `<details>` without a shared `name` attribute, without headings inside `<summary>`, and with a `list-style: none` + rotated `::before` marker, preserving multi-item comparison and screen-reader accessibility ("Do not put headings inside `summary`. JAWS and TalkBack expose `summary` as a button and drop any heading inside it").
