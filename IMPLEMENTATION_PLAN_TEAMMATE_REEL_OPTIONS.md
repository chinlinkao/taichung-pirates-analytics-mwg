# 隊友自助挑選與剪輯精華片段 — 四方案實作計畫 (IMPLEMENTATION_PLAN_TEAMMATE_REEL_OPTIONS.md)

> **建立日期**：2026-12-25  
> **版本狀態**：v1.1（**方案 1** `#share_reel=` 連播分享連結已於 `bbf2f2f` 實作、**方案 2** 隊友公開模式送件介面已於 `33d0311` 實作；方案 3A / 3B / 4 維持規劃階段）  
> **適用環境**：Vanilla TypeScript 前端（Vite 6 / MWG 1.0）＋ Python 3.11+ 剪輯引擎 ＋ GitHub Actions / Google Colab ＋ Cloudflare Worker（選配）＋ Windows 可攜式打包（選配）  
> **核心目標**：釐清目前靜態網站與私有原始切片之權限邊界，並提供 4 套從「零後端即時分享」到「隊友本機離線出片」之完整可落地實作藍圖，供球隊依維運成本與使用頻率分階段導入。

---

## 零、背景邊界與四方案總覽決策矩陣

### 1. 現況架構限制（為何隊友無法直接在瀏覽器或本機用既有管線剪片）

1. **原始素材權限與未成年隱私隔離**：
   - 既有剪片引擎（[storage.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/storage.py)）依賴 `.gitignore` 排除的私有對照表 `data/private_clip_catalog.json` 存取維護者 Google Drive 內的高畫質原始切片。
   - 公開部署至 GitHub Pages 的靜態資料（`web/public/data/highlights_index.json`）僅包含公開 YouTube 影片 ID、起訖秒數與事件摘要，不包含原始切片與 Drive 憑證，隊友端無權限亦無目錄對應可執行既有剪輯管線。
2. **瀏覽器同源與串流限制**：
   - 純靜態前端受限於 CORS 與 YouTube 串流保護，無法透過 `ffmpeg.wasm` 直接於瀏覽器擷取內嵌 YouTube 影片並合併匯出 `.mp4`。
3. **正式版網站的操作斷層**：
   - 目前 [reel-cart.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/reel-cart.ts) 透過 `enableCloudPublish = Boolean(import.meta.env?.DEV)` 在正式版隱藏了「`☁️ 雲端剪輯上傳 YT`」按鈕與雲端面板，但仍保留 `⬇️ 下載配方檔` 與本機指令預覽 `python scripts/build_player_reel.py --recipe "./reel_recipe_YYYYMMDD_HHMMSS.json"`。一般隊友與家長電腦並無 Python、FFmpeg 或專案環境，分享網站後在此處會遇到明顯斷層。

### 2. 四方案完整比較矩陣

| 比較面向 | 方案 1：精華連播分享連結 | 方案 2：配方送交 → 維護者雲端一鍵出片 | 方案 3：隊友自助提交 → 觸發雲端剪輯（3A / 3B） | 方案 4：隊友本機離線剪片工具（YT 來源） |
| :--- | :--- | :--- | :--- | :--- |
| **隊友操作門檻** | 極低（一鍵複製／點開連結） | 極低（手機挑片 → 複製或下載配方傳給管理員） | 極低（3A 需 GitHub 帳號；3B 免帳號輸入通關碼） | 中（下載壓縮包、拖曳 JSON 檔執行） |
| **成片畫質／字卡** | YouTube 原串流連播（無自訂字卡與轉場） | 最高（Drive 原檔 1080p + 轉播級字卡 + 9:16 智慧構圖） | 最高（同方案 2） | 中（YouTube 二次壓縮，可保留既有字卡） |
| **隱私與密鑰安全** | 最高（純公開靜態資料，Hash 不進伺服器 Log） | 最高（Drive / OAuth 零外流） | 高（3A 人工標籤核准；3B Worker 隔離密鑰＋通關碼） | 高（不碰維護者 Drive 原始檔與上傳憑證） |
| **YouTube API 配額影響** | 零消耗 | 每次出片耗 `1,600 units`（每日上限 `10,000 units`） | 同左，需設每日配額鎖（建議每日 4–5 支） | 零消耗（不上傳至球隊頻道） |
| **開發工作量** | 低（純前端，約半天） | 低（純前端文案與格式，約半天） | 3A 中低（Actions + Issue）；3B 中（含 Worker） | 高（新來源後端 + `.exe` 打包 + 防毒/反爬蟲維護） |
| **後續維運成本** | 幾乎為零 | 低（管理員貼上 JSON 觸發既有工作流） | 3A 低；3B 需維護 Cloudflare KV 與 PAT 期限 | 高（`yt-dlp` 易受 YouTube 反爬蟲影響需頻繁更新） |
| **適用情境** | 挑幾球馬上傳 LINE 群／親友觀看 | 偶爾產出個人年度精華 `.mp4` 並上架網站 | 申請頻繁，想降低管理員複製貼上工時 | 隊友堅持要自行在本機產出 `.mp4` 檔案 |

### 3. 建議分階段導入路線圖

```mermaid
flowchart LR
    P0["現況：公開站僅顯示\n本機 Python CLI 指令"] --> P1["Phase 1（優先落地）\n方案 1：連播分享連結\n+ 方案 2：隊友送件 UI"]
    P1 --> P2["Phase 2（需求成長時）\n方案 3A：Issue 表單＋approved 標籤\n或 方案 3B：Worker＋球隊 PIN"]
    P2 --> P3["Phase 3（選配・高需求才做）\n方案 4：YouTube 公開來源\nWindows 可攜式剪片工具"]
```

---

## 一、方案 1 — 純前端「精華連播分享連結」（免剪輯・零伺服器・零配額）

### 1. 核心設計

- **URL 承載策略**：採用 **URL Hash** `#share_reel=<base64url>`（而非 Query String），避免與 [store.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/core/store.ts) 的 `URLSearchParams`（`?tab=...&uid=...&era=...`）互相覆寫，且 Hash 片段依瀏覽器規範不會傳送至伺服器 Access Log。
- **精簡載荷契約（`SharedReelPayloadV1`）**：
  ```ts
  {
    v: 1,
    t?: string,                         // 選填：自訂連播標題（建議遮罩名）
    c: string[],                        // 必填：依播放順序排列之 clip_id 清單
    m?: Record<string, [number, number]> // 選填：僅記錄非零微調 [start_delta_s, end_delta_s]
  }
  ```
- **純原生編碼（Baseline Widely available）**：
  - 使用原生 `TextEncoder` / `TextDecoder` 搭配 UTF-8 安全的 URL-safe Base64（`+` → `-`、`/` → `_`、去除尾端 `=`），支援繁體中文標題且**零額外 npm 套件**。
  - 預設長度安全上限（例如編碼後 Hash `<= 4,000` 字元；實務可容納約 150–200 球）；超過上限時不產生失效長網址，改於 `role="status"` 提示使用者改用「下載配方檔」。
- **訪客隔離保護**：點開分享連結時，微調偏移量僅以唯讀方式套用於該次連播佇列，**絕不覆寫**訪客既有 `localStorage` 中的 `pirates-reel-cart-v1` 與 `pirates-reel-clip-trims-v1`；另提供一鍵「＋ 複製到我的剪輯車」供訪客主動收藏。

### 2. 涉及檔案與改動清單

| 動作 | 檔案路徑 | 具體改動說明 |
| :--- | :--- | :--- |
| **[MODIFY]** | [highlights.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/types/highlights.ts) | 新增 `SharedReelPayloadV1` 與 `DecodedSharedReel` 型別定義。 |
| **[MODIFY]** | [highlights-store.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/core/highlights-store.ts) | 新增純函式 `encodeSharedReelHash(payload)`、`decodeSharedReelHash(hash)`、`buildSharedReelUrl(baseUrl, clips, opts)` 與方法 `resolveSharedReelClips(payload)`（相容 `isSharded()` 分片載入，透過 `loadMatchSeason()` 補齊對應年份分片後解析；失效 `clip_id` 優雅跳過並回報 `missingCount`）。 |
| **[MODIFY]** | [reel-cart.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/reel-cart.ts) | 於 `exportBtnRow` 新增 MWG `copy-button`（`command="--copy"`、`commandfor="reel-share-url-source"`）**「🔗 複製連播分享連結」**，沿用既有 `bindCopyButtonContainer(root)` 單一事件委派與按鈕外部 `role="status"` live region；空車時自動 `disabled`；若網址過長則即時提醒改下載配方檔。 |
| **[MODIFY]** | [main.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/main.ts) | 於 `highlightsStore` 載入就緒後檢查 `window.location.hash` 是否含 `#share_reel=`；解碼成功後解析片段（含分片補載），自動呼叫 `highlightDrawer.openWithQueue(clips, title, 0)` 開啟連播抽屜並顯示失效片段提醒（若有）。 |
| **[MODIFY]** | [highlight-drawer.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/highlight-drawer.ts) | 擴充 `openWithQueue` 選填參數 `{ sharedReadOnlyTrims?, isSharedQueue? }`：播放與 250ms 時間守衛優先套用唯讀分享微調而不寫入訪客 `localStorage`；於佇列工具列顯示「分享唯讀模式」提示橫幅與「＋ 複製到我的剪輯車」按鈕。 |
| **[MODIFY]** | [components.css](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/styles/components.css) | 新增分享橫幅與工具列樣式（支援光暗雙模 token、手機 `375px` 寬度自動換行、觸控目標尺寸達標）。 |
| **[MODIFY]** | [highlights.test.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/tests/highlights.test.ts) | 新增單元測試：UTF-8 中文標題編碼／解碼往返、非零微調還原、損毀或非法版本 Hash 安全回傳 `null`、超大清單長度上限保護、失效 `clip_id` 過濾與不覆寫訪客 `localStorage` 驗證。 |

### 3. 防呆與隱私注意事項

- **MWG 規範**：複製連結按鈕遵循既有 `copy-button` 模式（`command="--copy"` + `click` fallback 單一路徑），不引入額外剪貼簿監聽器。
- **隱私提示**：自訂標題欄位提示使用者在公開分享連結中優先使用遮罩名（如 `高〇展`），避免真實姓名隨 LINE 訊息擴散。
- **網址清潔**：訪客關閉分享佇列時不強行 `reload`，可用 `history.replaceState` 選擇性移除 `#share_reel=` 或保留以便重新整理重播。

### 4. 驗證閘道（依 `AGENTS.md`）

```powershell
Set-Location web; npm run typecheck; npm test; npm run build
npx.cmd modern-web-guidance@latest legacy-scan ./web/src
```

手動確認：
1. 在「精華影音剪輯」挑 3–5 球（含中文標題與 1 球秒數微調）→ 點擊「🔗 複製連播分享連結」。
2. 開啟無痕視窗貼上連結 → 確認自動彈出影音抽屜、依序連播、微調秒數生效且不污染無痕視窗剪輯車。
3. 確認原本 URL Query 篩選參數（如 `?tab=player&uid=...`）未被破壞。

---

## 二、方案 2 — 隊友配方送交 → 維護者雲端一鍵出片（正式版 UI 優化＋複用既有發布引擎）

### 1. 核心設計

- **雙模式 UI 清晰分離**：
  - **維護者開發模式（`enableCloudPublish === true`，即本機 `import.meta.env.DEV`）**：維持現況完整功能（`⬇️ 下載配方檔`、`複製剪片指令`、`☁️ 雲端剪輯上傳 YT` 面板與本機 CLI 指令預覽）。
  - **隊友公開模式（`enableCloudPublish === false`，即 GitHub Pages 正式版）**：隱藏對一般隊友無意義且造成困惑的 Python CLI 區塊（`clips-cmd-preview`），改顯示友善的 **3 步驟送件卡片**：
    1. 確認標題（建議使用遮罩名如 `高〇展`）與輸出比例（`16:9` / `9:16`）。
    2. 點擊 **「📋 複製精華配方（傳給管理員）」**（或 **「⬇️ 下載精華配方檔」**）。
    3. 將文字或 JSON 檔傳送給球隊影片管理員，完成後將上傳至 YouTube 並登記回對應球員的「🏆 年度個人精華」。
- **零新增後端**：完全複用專案已建置完成之三棲發布管線：
  - 通道 A：[build-player-reel.yml](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/.github/workflows/build-player-reel.yml)（GitHub Actions 全自動）
  - 通道 B：[colab_player_reel_publish.ipynb](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/notebooks/colab_player_reel_publish.ipynb)（Google Colab T4/L4 GPU 加速 + Drive 備份）
  - 共用引擎：[publish_player_reel.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/scripts/publish_player_reel.py)

### 2. 涉及檔案與改動清單

| 動作 | 檔案路徑 | 具體改動說明 |
| :--- | :--- | :--- |
| **[MODIFY]** | [highlights-store.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/core/highlights-store.ts) | 新增純函式 `formatTeammateSubmissionText(bundle, clips, getTrim)`，輸出適合貼上 LINE／Email 的精簡申請文字：包含標題、球員／合輯範圍、片段數、預估片長、微調數量與單行 `compactJson`（`ReelRecipe v1.1`）。 |
| **[MODIFY]** | [reel-cart.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/reel-cart.ts) | 調整 `else`（`!enableCloudPublish`）分支：隱藏 `cmdCode`（Python 指令）與本機 PowerShell 說明；改顯示「⬇️ 下載精華配方檔」、「📋 複製精華配方（傳給管理員）」（沿用 MWG `copy-button` 與 `bindCopyButtonContainer(root)`）、隊友 3 步驟說明卡，以及未成年隱私遮罩名提示（`titlePrivacyHint` 改為雙模式皆顯示，或依模式調整文案）。 |
| **[MODIFY]** | [components.css](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/styles/components.css) | 新增 `.reel-teammate-guide`、`.reel-teammate-steps` 等樣式，沿用既有設計 token 支援亮／暗雙模與手機單欄佈局。 |
| **[MODIFY]** | [highlights.test.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/tests/highlights.test.ts) | 新增測試：`formatTeammateSubmissionText()` 格式與單行 JSON 可解析性驗證；`createReelCart({ enableCloudPublish: false })` 不顯示 `python scripts/build_player_reel.py` 且正確渲染隊友送件介面；`enableCloudPublish: true` 保留完整開發者功能不退化。 |

### 3. 維護者收到配方後之出片 SOP

1. 從隊友傳來的訊息中複製 `compactJson`（或開啟下載的 `reel_recipe_*.json`）。
2. 前往 GitHub Actions → `build-player-reel.yml` → `Run workflow`：
   - 貼上 `recipe_json`、`privacy_status: unlisted`、`register_to_list: true`。
   - 建議大型或跨球員合輯先勾選 `dry_run: true` 確認所有雲端切片存在與總片長。
3. （或開啟 Colab Notebook `colab_player_reel_publish.ipynb`，於 Cell 3 貼上 JSON 並執行，可同時保留 `.mp4` 備份於 `MyDrive/pirates_baseball/outputs/reels/`）。
4. 流程自動完成：剪輯成片 → 上傳 YouTube（預設不公開並加入 `"Pirates Player Reels"` 播放清單）→ 經 `sanitize_public_reel_title()` 與 [check_privacy_hygiene.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/scripts/check_privacy_hygiene.py) 稽核 → 寫入 `config/player_reels.yaml` → 重建公開索引並部署 GitHub Pages。

### 4. 驗證閘道（依 `AGENTS.md`）

```powershell
Set-Location web; npm run typecheck; npm test; npm run build
npx.cmd modern-web-guidance@latest legacy-scan ./web/src
```

---

## 三、方案 3 — 隊友自助提交 → 審核／自動觸發雲端剪輯（雙軌設計 3A / 3B）

### 共通硬約束（3A 與 3B 皆必須遵守）

1. **YouTube API 配額保護**：YouTube Data API v3 預設每日配額 `10,000 units`，單支 `videos.insert` 耗費 `1,600 units`（理論上限約 6 支／日，考量播放清單與查詢建議限制每日最多 **4–5 支**）。
2. **前端零密鑰暴露**：GitHub Pages 靜態程式嚴禁內嵌任何 Google OAuth token、GitHub PAT 或通關密碼明文。
3. **輸入校驗與隱私閘門**：任何外部提交的 `recipe_json` 必須通過嚴格 Schema 驗證（`schema_version == "1.1"`、`clip_ids` 為非空清單且上限建議 `<= 30` 球、禁用任何路徑穿越或控制字元），且公開登記前必經 [check_privacy_hygiene.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/scripts/check_privacy_hygiene.py)。

---

### 軌跡 3A（免架站・零成本・推薦首選）：GitHub Issue 表單 + `approved` 標籤觸發

透過 GitHub 原生 Issue Form 收集申請，並保留管理員「貼上 `approved` 標籤」的單鍵審核閘門，零伺服器維護且完全杜絕路人耗盡 YouTube 配額。

#### 涉及檔案與改動清單

| 動作 | 檔案路徑 | 具體改動說明 |
| :--- | :--- | :--- |
| **[NEW]** | `.github/ISSUE_TEMPLATE/player-reel-request.yml` | 建立結構化申請表單，欄位包含：`applicant`（申請人稱呼／背號，提醒勿填真名）、`recipe_json`（必填 textarea，貼上前端精簡 JSON）、`privacy_status`（下拉 `unlisted` / `private` / `public`，預設 `unlisted`）、`register_to_list`（核取框，預設勾選）。自動掛上 `reel-request` 標籤。 |
| **[MODIFY]** | [build-player-reel.yml](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/.github/workflows/build-player-reel.yml) | 新增 `workflow_call:` 觸發定義（輸入參數與既有 `workflow_dispatch` 對齊），並將 `/tmp/reel_publish_summary.json` 之 `youtube_url`、`public_title`、`included_clips`、`duration_s` 曝露為 job `outputs`，維持既有手動觸發相容性。 |
| **[NEW]** | `.github/workflows/reel-request-approval.yml` | 監聽 `issues: [labeled]`：<br>1. 條件把關：僅當 `label.name == 'approved'` 且原 Issue 含 `reel-request` 標籤時啟動。<br>2. 權限檢查：驗證 `github.event.sender.login` 屬於倉庫維護者白名單（避免外部帳號誤觸）。<br>3. 解析與校驗：執行下方 `parse_reel_request_issue.py` 從 Issue Body 擷取 `recipe_json`、檢查 Schema、`clip_ids` 數量上限與隱私規則；失敗則自動於 Issue 留言退件原因並加上 `invalid-recipe` 標籤。<br>4. 呼叫共用工作流：`uses: ./.github/workflows/build-player-reel.yml`（`secrets: inherit`）。<br>5. 自動結案回覆：成功後以 `gh issue comment` 回覆 YouTube 連結、成片片長與登記狀態，移除 `reel-request` 並加上 `completed` 標籤後關閉 Issue。 |
| **[NEW]** | `scripts/parse_reel_request_issue.py` | 純 Python 解析與驗證腳本（支援單元測試）：解析 GitHub Issue Form 產生的 `### <label>` Markdown 區段、以 `ReelRecipe` 模型（[models.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/models.py)）驗證、檢查 `len(clip_ids) <= 30`、確認無禁用路徑字詞，並輸出 GitHub Actions `GITHUB_OUTPUT`。 |
| **[MODIFY]** | [reel-cart.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/reel-cart.ts) | 公開模式新增原生連結 `<a target="_blank" rel="noopener noreferrer">` **「📮 送出剪輯申請 ↗」** 連向 Issue Form；點擊時順帶靜默複製 `compactJson` 至剪貼簿（避免長 JSON 塞進 URL 遭 GitHub 或瀏覽器截斷）並以 `role="status"` 提示「已複製配方，請在新頁面貼上並送出」。 |
| **[NEW]** | `tests/test_parse_reel_request_issue.py` | 離線單元測試：正常 Issue Body 解析、缺欄／非法 JSON 拒絕、超過片段上限拒絕、重複 `approved` 標籤冪等防呆、含有禁用路徑字串阻擋。 |

---

### 軌跡 3B（免 GitHub 帳號・進階全自動）：Cloudflare Worker + Team PIN + KV 每日配額鎖

當球隊家長多數沒有 GitHub 帳號，且希望達成「手機網頁按送出即排隊剪輯」時導入。

#### 整體資料流

```mermaid
flowchart LR
    Web["靜態網頁 (GitHub Pages)\n隊友挑片 + 輸入球隊通關碼"] -- "HTTPS POST /api/submit-reel" --> CF["Cloudflare Worker\n(workers/reel-dispatch)"]
    CF --> Check{"1. PIN Constant-time 比對\n2. ReelRecipe v1.1 驗證\n3. KV 每日配額 <= 4 次\n4. 單 IP 節流"}
    Check -- "失敗 (401/400/429)" --> Web
    Check -- "通過" --> GH["GitHub REST API\nworkflow_dispatch\n(build-player-reel.yml)"]
    GH --> YT["雲端剪輯 → 上傳 YT\n→ 登記個人精華清單"]
```

#### 涉及檔案與改動清單

| 動作 | 檔案路徑 | 具體改動說明 |
| :--- | :--- | :--- |
| **[NEW]** | `workers/reel-dispatch/src/index.ts` | 獨立 Cloudflare Worker（**不放入 `web/`**，避免破壞純靜態建置與 MWG 掃描）：<br>• 處理 CORS 白名單（僅允許正式 GitHub Pages網域與本機 dev）。<br>• `POST /api/submit-reel` 依序檢查：Content-Length 上限、球隊通關碼 `TEAM_PIN`（使用 `crypto.subtle.timingSafeEqual` 等長雜湊常數時間比對）、`ReelRecipe v1.1` 欄位與 `clip_ids.length <= 30`、KV 每日計數器（鍵值 `quota:YYYY-MM-DD`，上限預設 `4`）與單 IP 滑動冷卻（例如每 10 分鐘最多 1 次）。<br>• 通過後以最小權限 Fine-grained GitHub PAT（僅授予單一 Repo 的 `actions: write`）呼叫 `POST /repos/{owner}/{repo}/actions/workflows/build-player-reel.yml/dispatches`。<br>• 失敗時回傳清楚中文錯誤訊息與 `400 / 401 / 429` 狀態碼，絕不回傳內部 Token 或 Stack Trace。 |
| **[NEW]** | `workers/reel-dispatch/wrangler.toml` | Worker 設定檔，宣告 KV Namespace `REEL_QUOTA_KV`、允許網域與每日上限變數（`DAILY_LIMIT = "4"`）。Secrets（`TEAM_PIN`、`GH_DISPATCH_TOKEN`）一律透過 `wrangler secret put` 注入，嚴禁入庫。 |
| **[MODIFY]** | [reel-cart.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/reel-cart.ts) | 讀取選填環境變數 `import.meta.env.VITE_REEL_SUBMIT_ENDPOINT`：僅當有設定時才渲染「通關碼輸入框＋送出雲端剪輯」表單；**未設定時維持 100% 純靜態零後端**。提交時處理中文輸入與按鈕 `disabled` 防連點，成功後於 `role="status"` 顯示佇列已排入並提示完成後於「🏆 年度個人精華」查看。 |
| **[MODIFY]** | [highlights.test.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/tests/highlights.test.ts) | 驗證 `VITE_REEL_SUBMIT_ENDPOINT` 未設定時不渲染提交表單；有設定時能正確處理 `200` / `401`（通關碼錯誤）/ `429`（今日額度已滿）狀態訊息。 |

### 風險防呆與驗證計畫

- **防重複提交與併發鎖**：[build-player-reel.yml](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/.github/workflows/build-player-reel.yml) 已設定 `concurrency: { group: "data-pipeline", cancel-in-progress: false }`，多筆提交將自動依序排隊不互相衝突。
- **Worker 金鑰輪替**：Fine-grained PAT 設定 90 天有效期與最小權限（僅 `Actions: Read and write`），於團隊文件記錄提醒輪替日期。
- **驗證指令**：
  ```powershell
  .venv\Scripts\python.exe -m pytest tests/test_parse_reel_request_issue.py -v
  Set-Location web; npm run typecheck; npm test; npm run build
  npx.cmd modern-web-guidance@latest legacy-scan ./web/src
  ```

---

## 四、方案 4 — 隊友本機離線剪片工具（YouTube 公開來源模式 + Windows 免安裝打包版）

### 1. 核心設計

- **定位**：在不暴露維護者 Google Drive 原始檔、亦不消耗維護者 YouTube 上傳配額的前提下，讓堅持自行本機產出 `.mp4` 的隊友，直接將網站下載的 `reel_recipe_*.json` 剪輯成片。
- **重用既有渲染核心**：僅新增「**公開 YouTube 來源後端**」取得單段 `.mp4` 至本地快取，後續全部無縫接軌既有的轉碼與合成管線：
  - [transcoder.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/transcoder.py)（標準化與音量正規化）
  - [framing.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/framing.py)（`9:16` 智慧構圖）
  - [graphics.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/graphics.py)（片頭尾統計卡、Lower-Third 字幕）
  - [assembler.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/assembler.py)（拼接與章節輸出）

### 2. 涉及檔案與改動清單

| 動作 | 檔案路徑 | 具體改動說明 |
| :--- | :--- | :--- |
| **[NEW]** | `tools/player_reel/youtube_source.py` | 實作 `YouTubePublicBackend(ClipStorageBackend)`：<br>• 依 `ClipRecord` 內之 `yt_id`、`t`、`d` 與選填 `ClipTrimSpec` 計算目標區間 `[start_s, end_s]`。<br>• 透過 `yt-dlp` 執行精準區間下載：`--download-sections "*{start_s}-{end_s}" --force-keyframes-at-cuts` 並限制最高 `1080p` mp4（`bv*[height<=1080][ext=mp4]+ba[ext=m4a]/b[height<=1080]`）。<br>• 支援選配 `--cookies-from-browser chrome|edge|firefox` 因應 YouTube Bot 驗證。<br>• 沿用既有原子寫入 `.tmp.*` + `os.replace()` 與 `probe_media()` 驗證，確保快取檔毀損可自動重抓。 |
| **[MODIFY]** | [storage.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/storage.py) | 註冊 `youtube_public` 至 `build_storage_backend()` 工廠函式。 |
| **[MODIFY]** | [catalog.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/catalog.py) | 新增 `load_public_catalog(source_path_or_url)`：允許免 `data/private_clip_catalog.json`，直接讀取本機或 GitHub Pages 線上公開的 `highlights_index.json`（含相容分片 `highlights_meta.json` + `highlights_YYYY.json`）轉換為 `ClipRecord` 清單。 |
| **[MODIFY]** | [build_player_reel.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/scripts/build_player_reel.py) | 於 `--storage` 加入 `youtube_public` 選項，並新增 `--public-index <path_or_url>` 與 `--cookies-from-browser <browser>` 參數；選用 `youtube_public` 時自動略過私有 catalog 存在性檢查。 |
| **[NEW]** | `scripts/teammate_reel_cli.py` | 給非工程師隊友用的極簡入口：支援直接將 `reel_recipe_*.json` **拖曳到執行檔圖示上**啟動，自動抓取線上最新 `highlights_index.json`、顯示繁體中文進度提示、將成片輸出至使用者「下載」或同目錄 `outputs/`，並在結束時停留畫面顯示檔案位置（避免視窗一閃而過）。 |
| **[NEW]** | `tools/packaging/pirates_reel_builder.spec` | PyInstaller 打包設定檔：內附 `ffmpeg.exe`、`ffprobe.exe`、`yt-dlp.exe` 與繁體中文字型 `NotoSansCJKtc-Bold.otf`（預估壓縮包體積約 80–120 MB）。另於打包說明附上「Python Embeddable + `.bat` 拖曳啟動器」替代方案，以大幅降低防毒軟體誤報率。 |
| **[NEW]** | `.github/workflows/release-teammate-tool.yml` | （選配）手動 `workflow_dispatch` 於 `windows-latest` 自動建置並將免安裝 `.zip` 上傳至 GitHub Releases，方便隊友下載與取得最新版 `yt-dlp`。 |
| **[NEW]** | `tests/test_youtube_source.py` | 全 Mock 單元測試（不實際連網）：`load_public_catalog()` 解析公開索引與分片、區間參數計算（含 `ClipTrimSpec` 套用與 `>= 0` 下限保護）、`yt-dlp` 失敗重試／錯誤回報、以及原子快取命中測試。 |

### 3. 實務限制與風險清單（導入前須先評估）

| 風險項目 | 具體影響 | 緩解對策 |
| :--- | :--- | :--- |
| **YouTube 反爬蟲／Bot 驗證／PO Token** | 隊友家用 IP 跑 `yt-dlp` 可能遇到 `Sign in to confirm you're not a bot` 或下載限速失敗，家長端排錯成本高。 | 提供 `--cookies-from-browser edge` 選項、整合定期更新 `yt-dlp` 說明；仍失敗時引導改走方案 2／3。 |
| **Windows SmartScreen 與防毒誤報** | 未經商業程式碼簽章（Code Signing）的 PyInstaller `.exe` 容易被 Windows Defender 攔截警告。 | 優先提供 **Python Embeddable + `.bat` 拖曳腳本**，並於 README 提供 SHA256 校驗碼與放行圖解。 |
| **畫質較原始檔略低** | 來源經過 YouTube 一次轉碼壓縮，再經本地剪輯拼接屬於二次編碼。 | 下載優先鎖定 `1080p` 最高碼率串流，並提示追求最佳收藏畫質者改用方案 2／3。 |
| **整場精華前擴微調限制** | 該球來源若為整場精華影片（`video_source === "highlight"`），將起點大幅往前拉長可能切到前一球尾端。 | 終端機列印明確警告並於 `report.json` 記錄 `trim_warnings`。 |
| **不同步回網站個人精華清單** | 隊友本機剪出的 `.mp4` 僅存於自己電腦，不會自動上傳至球隊 YouTube 或登記進網站「🏆 年度個人精華」。 | 清楚界定用途：自行存檔／傳家族群組用方案 4；要登上球隊網站用方案 2／3。 |

### 4. 測試與驗證計畫

1. **離線單元測試**：
   ```powershell
   .venv\Scripts\python.exe -m pytest tests/test_youtube_source.py tests/test_player_reel_publish.py -v
   ```
2. **本機實機短片驗證**（挑 2–3 球公開片段，無私有 catalog 環境測試）：
   ```powershell
   .venv\Scripts\python.exe scripts/build_player_reel.py --recipe "./reel_recipe_sample.json" --storage youtube_public --public-index "./web/public/data/highlights_index.json"
   ```
   確認產出 `.mp4` 播放順暢、中文字卡無方塊亂碼、音畫同步且秒數微調生效。

---

## 五、附錄與建議分階段推行路線

### 1. 推薦落地順序

1. **第一階段（投入最低、立即解決 90% 隊友痛點）**：同時實作 **方案 1（連播分享連結）＋ 方案 2（正式版隊友送件 UI）**。
   - 純前端改動、零後端、零新增 Secrets、零 YouTube 配額風險。
   - 隊友立刻能「挑片 → 複製連結丟群組連播」，真正想要 `.mp4` 時也能順暢「複製／下載配方交給管理員雲端一鍵出片」。
2. **第二階段（申請量明顯上升時）**：導入 **方案 3A（GitHub Issue 表單 + `approved` 標籤）**；若多數家長反映不想註冊 GitHub 帳號，再升級 **方案 3B（Cloudflare Worker + 球隊 PIN + 每日配額鎖）**。
3. **第三階段（僅在隊友強烈要求本機自剪時評估）**：實作 **方案 4（YouTube 公開來源後端 + Windows 可攜式工具）**，並先由 2–3 位熱心家長試跑，確認 `yt-dlp` 穩定度與防毒體驗可接受後再全隊開放。

### 2. 補充備註：方案 5（唯讀共用 Google Drive + 隊友簡化 Colab）

若未來有少數熟悉 Google Colab 操作的家長希望直接讀取原始 1080p 切片自行大量剪輯，可另行評估提供「不含 YouTube 上傳與 Git 推送憑證」的簡化版 Colab Notebook，並開放對應資料夾的 **唯讀共用權限**。  
> [!WARNING]
> 開放 Google Drive 唯讀權限前，**務必先完成全量資料夾與檔名隱私盤點**，確認任何目錄與切片檔名均不含其他未成年隊員的真實姓名或可識別個資。
