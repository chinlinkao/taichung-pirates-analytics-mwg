# Modal Serverless GPU 全自動雲端排程實行計畫與維運手冊 (IMPLEMENTATION_PLAN_MODAL_CLIPS_SCHEDULE.md)

> **建立日期**：2026-12-09  
> **執行環境**：Modal Serverless GPU（**NVIDIA L4** ＋ CPU 守門排程）＋ Google Drive（`rclone`）＋ GitHub Actions / GitHub Pages  
> **核心目標**：接在每日 **09:41** GitHub Actions 賽果同步與 **10:15** Meta Muse 影片上傳 Google Drive 之後，於每日台灣時間 **10:45** 自動啟動雲端檢查與三軌 GPU 影片定位，完全免開本機電腦、免開 Colab 瀏覽器即可全自動更新影片片段、GameDay 網頁並發布上線。

---

## 一、三段式全自動雲端排程時間軸

| 台灣時間 (UTC+8) | 執行平台 | 任務內容 | 產出與影響 |
| :---: | :--- | :--- | :--- |
| **09:41** | GitHub Actions ([update-data.yml](.github/workflows/update-data.yml)) | 抓取官網最新賽果與 YouTube 官方頻道配對 | 更新 `main` 分支之 `data/pirates.db` 與 `web/public/data/pirates.json` |
| **10:15** | Meta Muse VM（已部署） | 依最新 `pirates.db` 下載未開賽／剛完賽影片 | 上傳 `{YYYY-MM-DD}_{video_id}.mp4` 至 Google Drive `yt_daily_job/cloud_sync_upload` |
| **10:45** | Modal 階段一（CPU 守門，`cpu=1.0`） | 讀取 `rclone lsjson` 清單與最新 `pirates.db`（0 MB 下載） | 若無新片或待對齊場次，5～10 秒結束，**不啟動 GPU**（成本 < \$0.0005） |
| **10:45+** | Modal 階段二（按需 **L4 GPU** Worker） | 僅拉取待處理 MP4 ＋ 呼叫 [cloud_clips_update.py](scripts/cloud_clips_update.py) | 執行三軌 GPU 辨識（含無官網文字影片 GPU 預熱快取）、產出 GameDay、`verify.py`、回寫 Drive 快取並推送 `main` |
| **推送後** | GitHub Actions ([deploy-web.yml](.github/workflows/deploy-web.yml)) | 執行前端 `typecheck / test / build` 並部署 | 自動更新線上 GitHub Pages 戰情看板 |

```mermaid
flowchart TD
    S["Modal 內建 Cron<br/>每日 10:45 Asia/Taipei"] --> D["階段 1：CPU 守門函式 (cpu=1.0, max_containers=1)<br/>1) rclone lsjson 列出 yt_daily_job/cloud_sync_upload<br/>2) 輕量取得 origin/main 最新 pirates.db<br/>3) 比對 Drive video_timelines / transcripts 與 DB clips"]
    D --> C{"是否有待處理任務？"}
    C -- 無任務 --> Z["結束（未啟動 GPU，接近 $0）"]
    C -- 有任務 --> G["階段 2：按需啟動 NVIDIA L4 GPU Worker<br/>掛載 Modal Volume /vol (HF 模型 + Drive 快取鏡像)"]
    G --> DL["rclone copy --update<br/>僅拉取本次待處理 MP4 與增量快取"]
    DL --> RUN["呼叫 scripts/cloud_clips_update.py<br/>--muse-scope-mode muse_only --muse-archive-mode keep<br/>--precache-unpublished --require-gpu-provider --auto-git-push"]
    RUN --> FIN["finally：rclone copy --update 回寫快取與 logs 至 Drive<br/>(嚴禁 sync/delete) + volume.commit() + 清除暫存密鑰"]
    FIN --> GH["推送 main 自動觸發 GitHub Pages 部署"]
```

---

## 二、新增檔案總覽（對既有程式碼零入侵）

> 本次未修改任何 `src/clips_*.py`、`src/match_events.py`、`web/` 前端與 `notebooks/colab_clips_auto_sync.ipynb`。

| 檔案路徑 | 異動類型 | 職責說明 |
| :--- | :---: | :--- |
| [scripts/modal_clips_scheduler.py](scripts/modal_clips_scheduler.py) | **新增** | Modal 兩階段排程腳本：`dispatch_daily_clips_sync`（10:45 `Asia/Taipei` CPU 守門）、`run_gpu_clips_worker`（`L4` GPU + `/vol` 持久化 Volume）、`rclone copy --update` 安全同步、`decode_rclone_config`（`0o600` 隔離與 `finally` 清除）、支援本機 `modal run` 與無 `modal` 套件離線測試。 |
| [.github/workflows/trigger-modal-clips.yml](.github/workflows/trigger-modal-clips.yml) | **新增** | GitHub Actions 手動補跑按鈕（`workflow_dispatch`），支援設定 `since_date`、`run_data_sync_first`、`force_gpu`、`force_realign`、`auto_git_push`、`dry_run`。 |
| [tests/test_modal_clips_scheduler.py](tests/test_modal_clips_scheduler.py) | **新增** | 8 項離線 `pytest` 單元測試（驗證 Base64 解碼與遮罩、`lsjson` 解析與過濾、空轉跳過 GPU、無文字預熱觸發、昨日預熱今日補文字自動對齊、禁止破壞性 `sync`、異常時 `finally` 回寫、工作流與排程常數）。 |
| [IMPLEMENTATION_PLAN_MODAL_CLIPS_SCHEDULE.md](IMPLEMENTATION_PLAN_MODAL_CLIPS_SCHEDULE.md) | **新增** | 本上線部署與維運手冊。 |

---

## 三、一次性上線設定 SOP（含實戰排錯指引）

### 步驟 1：安裝、登入 Modal 與安全解鎖 GPU 額度
1. 前往 https://modal.com 註冊／登入帳號（Starter 方案享每月 **\$30 美元** 免費計算額度）。
2. 於本機終端機安裝 Modal CLI 並完成一次性瀏覽器登入授權（將憑證寫入 `%USERPROFILE%\.modal.toml`）：
   ```powershell
   .venv\Scripts\pip.exe install modal
   .venv\Scripts\modal.exe setup
   ```
3. **解鎖 L4 GPU 與設定消費上限（保證不超支）**：
   - 首次執行 GPU 函式前，Modal 會要求綁定付款方式（否則拋出 `Please add a payment method to use L4 GPU functions.`）。
   - 前往 https://modal.com/settings → **Usage & Billing → Manage payment details** 登記卡片。
   - **務必同時於同一頁設定 `Spending Limit = $30`**（與每月免費額度相同），達到上限即自動暫停工作、絕不額外扣款。

### 步驟 2：建立「永久有效」Google Drive `rclone` 設定並轉為 Base64
> [!WARNING]
> **避開 7 天過期陷阱**：於 Google Cloud Console 建立 OAuth 用戶端時，必須將 **Google Auth Platform → 目標對象（Audience）** 切換為「**正式發布（In Production）**」（個人自用免送 Google 審查），否則 Refresh Token 會每 **7 天**強制失效！

1. 若本機尚未安裝 `rclone`，於 PowerShell 安裝：
   ```powershell
   winget install Rclone.Rclone
   ```
2. **設定 Google Cloud 專案與 OAuth 同意畫面**（完全免費；若新建專案遇到「提高專案數上限」，無須申請配額，直接**沿用帳號既有專案**即可）：
   - 前往 https://console.cloud.google.com/ → **API 和服務 → 程式庫** → 搜尋並啟用 **Google Drive API**。
   - 進入 **Google Auth Platform → 品牌（Branding）**：
     - 應用程式名稱：`Pirates Rclone`
     - 使用者支援電子郵件／開發人員聯絡資訊：填入您的 Gmail
     - **應用程式首頁**（切為正式環境必填）：`https://chinlinkao.github.io/taichung-pirates-analytics-mwg/`
     - **應用程式隱私權政策連結**（切為正式環境必填）：`https://chinlinkao.github.io/taichung-pirates-analytics-mwg/#privacy`
     - **已授權網域**：新增 `github.io`
     - 按下最下方 **儲存（Save）**。
   - 切回 **目標對象（Audience）** → 確認使用者類型為 **外部（External）** → 點擊 **發佈應用程式（Publish App）**（若接著提示需要驗證，**略過不要送審**）。
   - 前往 **用戶端（Clients）** → 建立 **電腦版應用程式（Desktop app）** OAuth 用戶端 ID，取得 `Client ID` 與 `Client Secret`。
3. **以防換行互動指令建立 `gdrive` remote**（避免直接貼上帶入 `\n` 導致 `invalid key or value contains \n or \r` 錯誤）：
   ```powershell
   # 若 rclone 剛由 winget 安裝尚未重開終端機，可直接指定安裝路徑或重開後使用 rclone
   $rclone = (Get-Command rclone -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source)
   if (-not $rclone) {
     $rclone = (Get-ChildItem "$env:LOCALAPPDATA\Microsoft\WinGet\Packages" -Filter rclone.exe -Recurse | Select-Object -First 1 -ExpandProperty FullName)
   }
   $cid = (Read-Host "請貼上 Client ID").Trim()
   $csec = (Read-Host "請貼上 Client Secret").Trim()
   & $rclone config create gdrive drive client_id $cid client_secret $csec scope drive
   ```
   - 瀏覽器跳出授權畫面時，若看到「Google 尚未驗證這個應用程式」，點 **「進階」→「前往 Pirates Rclone（不安全）」→「繼續」**，看到 `Success!` 即完成。
4. 驗證是否能正常列出 Muse 資料夾與專案目錄：
   ```powershell
   & $rclone lsjson gdrive:yt_daily_job/cloud_sync_upload
   & $rclone lsjson gdrive:pirates_baseball/data
   ```
5. 將 `rclone.conf` 轉為單行 Base64（或由程式讀取寫入 Secret，不留明文）：
   ```powershell
   $rclonePath = (& $rclone config file | Select-String -Pattern "rclone\.conf").ToString().Trim()
   $b64 = [Convert]::ToBase64String([IO.File]::ReadAllBytes($rclonePath))
   $b64 | Set-Clipboard
   Write-Host "已將 RCLONE_CONFIG_B64 複製到剪貼簿，長度 =" $b64.Length
   ```

### 步驟 3：建立 Modal Secret（`pirates-cloud-secrets`）
至 Modal 網頁後台 https://modal.com/secrets/chinlinkao/main （**Secrets → Create new secret → Custom**）建立 **`pirates-cloud-secrets`**（或透過 `.venv\Scripts\modal.exe secret create pirates-cloud-secrets --from-json ...` 安全匯入），填入以下環境變數：

| Key | 必要性 | 說明與取得方式 |
| :--- | :---: | :--- |
| `RCLONE_CONFIG_B64` | 必填 | 步驟 2 產出之 `rclone.conf` Base64 單行字串 |
| `GEMINI_API_KEY` | 建議必填 | Google Gemini API Tier 1 金鑰（供軌道 C 盲區定位） |
| `GITHUB_PAT` | 自動推送必填 | 至 https://github.com/settings/personal-access-tokens/new 建立 **Fine-grained PAT**：Repository access 僅選 `chinlinkao/taichung-pirates-analytics-mwg`，Repository permissions 僅開 **Contents: `Read and write`**（其餘 `No access`） |
| `YT_COOKIES_B64` | 選填 | 若有非 Muse 影片需從 YouTube 下載時使用（`cookies.txt` Base64） |

### 步驟 4：雲端預檢、部署正式排程與控制台狀態判讀
Windows PowerShell 執行時建議先加上 UTF-8 環境變數避免 Rich 輸出中文編碼問題：
```powershell
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

# 1. 僅跑 CPU 守門預檢（0 GPU 費用，確認能讀到 Drive Muse 目錄與最新 pirates.db）
.venv\Scripts\modal.exe run scripts/modal_clips_scheduler.py --dry-run

# 2. 選用：實測跑一次完整 L4 GPU 流程但暫不推送 GitHub
.venv\Scripts\modal.exe run scripts/modal_clips_scheduler.py --no-auto-git-push

# 3. 正式部署上線（自動啟用每日台灣時間 10:45 排程）
.venv\Scripts\modal.exe deploy scripts/modal_clips_scheduler.py

# 4. 確認雲端 App 狀態
.venv\Scripts\modal.exe app list
```

> [!NOTE]
> **控制台狀態說明（`Inactive` 為正常待機狀態）**：
> 在 Modal 控制台（https://modal.com/apps/chinlinkao/main/deployed/pirates-clips-cloud-scheduler ）看到 `dispatch_daily_clips_sync` 與 `run_gpu_clips_worker` 顯示 **`Inactive`**、搭配 `Live containers: 0` 與右上角紅色 `Stop app`，代表排程已成功部署並處於**閒置零計費**狀態；每日 10:45 時間一到才會自動喚醒執行，執行結束後再度休眠。

### 步驟 5（選用）：啟用 GitHub 網頁／手機手動觸發按鈕
若希望在外面用手機開 GitHub App / 網頁就能補跑：
1. 至 Modal 後台 **Settings → API Tokens → New Token** 取得一組 `MODAL_TOKEN_ID` 與 `MODAL_TOKEN_SECRET`。
2. 至 GitHub Repository **Settings → Secrets and variables → Actions** 新增上述兩個 Secret。
3. 之後即可於 GitHub **Actions → 手動觸發 Modal GPU 雲端更新影片片段 → Run workflow** 一鍵啟動。

---

## 四、預估費用試算（對照 Modal 每月 \$30 免費額度）

- **平日無新片（CPU 守門 10 秒）**：約 **\$0.0002 / 次**，一個月 30 天合計 **< \$0.01**。
- **週末比賽日（1～4 支新片，L4 GPU 執行約 10～20 分鐘）**：L4 GPU 每小時約 \$0.80，單次約 **\$0.13～\$0.27**。
- **整月總計**（含 4 個週末＋每日守門）：約 **\$1.00～\$2.50 / 月**，遠低於 Modal 每月贈送的 **\$30** 免費額度（實質免費運作）。

---

## 五、驗證與測試結果

以下檢查皆於最後一次程式碼修改完成後實際執行並全數通過：

| 驗證項目 | 執行指令 | 實測結果 |
| :--- | :--- | :--- |
| Modal 排程器單元測試 | `.venv\Scripts\python.exe -m pytest tests/test_modal_clips_scheduler.py -v` | **8 passed**（已安裝 `modal 1.7.0` 環境下亦全數通過；涵蓋 Base64 解碼與遮罩、`lsjson` 解析、空轉跳過 GPU、無文字預熱觸發、補齊文字自動對齊、安全 `rclone copy`、異常時 `finally` 回寫、Workflow 與排程常數） |
| 全雲端編排單元測試 | `.venv\Scripts\python.exe -m pytest tests/test_cloud_clips_update.py -v` | **16 passed** |
| 三軌核心影片測試 | `.venv\Scripts\python.exe -m pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py -v` | **47 passed** |
| 核心資料庫驗算閘道 | `.venv\Scripts\python.exe src/verify.py` | **`[SUCCESS] 所有關鍵驗算全數通過！`**（僅既有 2 項未開賽空名冊/空賽程警告） |
| 靜態 JSON 匯出檢查 | `.venv\Scripts\python.exe src/export_json.py` | 成功匯出 `web\public\data\pirates.json`（415.55 KB），經比對僅時間戳差異後已執行 `git checkout -- web/public/data/pirates.json` 保持工作區乾淨 |
| `rclone` Drive 連線驗證 | `rclone lsjson gdrive:yt_daily_job/cloud_sync_upload` | **成功列出 4 支比賽影片**（`9HydnY01u4Y`、`GjvnuNQzPXE`、`HcKxIQOQRtc`、`bWF0F8RgXzo`）與 `pirates_baseball/data` 快取目錄 |
| Modal 雲端預檢實測 | `.venv\Scripts\modal.exe run scripts/modal_clips_scheduler.py --dry-run` | **exit code 0**（22s 完成；自動跳過已完成之 `9HydnY01u4Y`，精準鎖定 3 支 `2026-12-06` 新片待 L4 GPU 預熱快取） |
| Modal 正式部署上線 | `.venv\Scripts\modal.exe deploy scripts/modal_clips_scheduler.py` | **部署成功**（4.678s；App ID `ap-qBQnYQtT601KckClacLjDJ`，狀態 `deployed`，每日 `45 10 * * * Asia/Taipei`） |
