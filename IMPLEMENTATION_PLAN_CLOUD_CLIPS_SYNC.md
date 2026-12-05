# 全雲端「更新影片片段與 GameDay 網頁」實行計畫與改動總覽 (IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md)

> **建立日期**：2026-12-05  
> **適用環境**：Google Colab（T4 / L4 GPU）＋ Google Drive ＋ GitHub Actions / GitHub Pages  
> **核心目標**：將本機開發模式點擊「🎬 更新影片片段」（`web/vite-plugin-local-clips.ts`）所執行的 5 步驟流程（同步最新賽事資料庫 → 三軌影片定位 → 產出 GameDay 網頁與靜態 JSON → 實質異動比對 → 精準 Git 提交推送並觸發線上部署）完整遷移至全雲端執行，無需開啟本機電腦。

---

## 一、已確認之設計決策

1. **Notebook 組織方式**：新增專用日常雲端一鍵發布 Notebook [colab_clips_auto_sync.ipynb](notebooks/colab_clips_auto_sync.ipynb)，完整保留既有 [colab_pipeline_runner.ipynb](notebooks/colab_pipeline_runner.ipynb) 供歷史全庫批次補轉錄使用。
2. **選用前導賽果同步開關**：內建 `RUN_DATA_SYNC_FIRST = False` 開關（預設關閉，直接吃每日 09:41 GitHub Actions `update-data.yml` 同步的最新 `data/pirates.db`；若週日剛比完賽欲搶先更新，可設為 `True` 先執行 `run_pipeline.py --auto-current` 再接續影片定位與發布）。
3. **本機前端完全維持原樣**：不修改 `web/` 內任何檔案，保留本機開發模式「更新影片片段」按鈕與離線開發能力（零破壞）。
4. **雲端 GPU 預設規格**：預設採用 `--asr-mode voice_first`（搭配 Colab GPU 自動升級 `faster-whisper` `large-v3-turbo` + `float16` 及 `RapidOCR` CUDA 加速）與 `--vlm-mode blind_only`，並保留參數開關切換為 `speech_pa` 或其他模式。
5. **自動發布與安全退還 GPU**：Commit 訊息嚴禁包含 `[skip ci]`，確保推送後觸發 `.github/workflows/deploy-web.yml` 部署 GitHub Pages；Cell 5 以 `try ... finally` 包覆，無論成功、無異動或發生異常，皆先執行 `os.sync()` 同步寫入 Google Drive，再視開關自動呼叫 `runtime.unassign()` 釋放 Colab GPU 運算單元。

---

## 二、本機 vs 全雲端架構對照與四大關鍵解法

| 面向 | 本機「更新影片片段」現況 | 原有 Colab Notebook 缺口 | 全雲端解法（本次實作） |
| :--- | :--- | :--- | :--- |
| **1. Git 與 Drive 目錄邊界** | 本機 `data/` 為真實 Git 目錄，可直接 `git pull` 與 `git add data/pirates.db` | 將**整個 `data/`** 軟連結至 Google Drive，會破壞 Git 追蹤且 Drive 舊版 `pirates.db` 會遮蔽遠端每日新增賽事 | **分層掛載**：`/content/workspace/data/` 保持真實 Git 目錄（以完整歷史 `git clone` 取得最新 `origin/main`，SQLite 跑在 Colab 本機 SSD 避免 FUSE 鎖檔）；**僅將 `.gitignore` 內 5 個大型快取子目錄**（`raw_html`、`transcripts`、`video_timelines`、`scorebug_cache`、`vlm_cache`）軟連結至 Google Drive |
| **2. GameDay 與靜態 JSON 同步** | 依序執行 `export_pbp_review.py --all` → `export_clips_json.py` → `export_json.py` | 僅跑 `export_clips_json.py` 並複製到 Drive，未產生 `web/public/gameday/*.html`、`data/review_pages/*` 與主站 `pirates.json` | 完整納入 `export_pbp_review.py --all` → `export_clips_json.py` → `export_json.py` → 強制驗證閘道 `src/verify.py`（利用軟連結之 Drive `raw_html/matches/` 產出全庫場次） |
| **3. GitHub 自動推送與併發保護** | 透過本機 Git 憑證 `git commit & push origin main` | 無 Git 推送機制，須回本機執行 `sync_colab_outputs.py` 與 `realign_all_matches.py` | 透過 Colab Secrets 讀取最小權限 Fine-grained PAT（`GITHUB_PAT`），以權限 `0o700` 之記憶體級暫存 `GIT_ASKPASS` 腳本驗證（Token 不寫入腳本或 `.git/config`，日誌遮罩 `***REDACTED***`）；推送前先檢查 `origin/main` 是否在執行期間異動 `data/pirates.db` 或白名單檔案，防止二進位覆蓋衝突 |
| **4. YouTube 機房 IP 限制** | 本機家用網路直接呼叫 `yt-dlp` 下載 | Colab 機房 IP 遇到尚未預載至 Drive 的全新賽事影片容易觸發 YouTube 登入驗證 | **三層防呆**：① 優先命中 Drive `videos/` / `audios/` 預載影音；② 自動載入並驗證 Drive `data/cookies.txt`（僅顯示欄位名稱）；③ 開跑前執行 Preflight 檢查（`yt-dlp --simulate` 抽測缺快取新片），不可讀時於開啟長任務前即刻中止並印出指引 |

---

## 三、系統資料流與執行步驟

```mermaid
flowchart TD
    A["Colab GPU 環境 (T4 / L4)<br/>/content/workspace (本機 SSD)"] --> B["步驟 1：git clone / pull --rebase origin main<br/>取得每日 update-data.yml 最新 pirates.db"]
    B --> C["分層掛載 Google Drive<br/>僅軟連結 .gitignore 快取子目錄<br/>(raw_html / transcripts / video_timelines / scorebug_cache / vlm_cache)"]
    C --> D["Preflight 檢查<br/>驗證 GEMINI_API_KEY / GITHUB_PAT / 新片快取或 cookies.txt"]
    D --> E["步驟 2：src/clips_pipeline.py<br/>抓取新場次 myscore HTML + 三軌 GPU 定位"]
    E --> F["步驟 3：export_pbp_review --all<br/>+ export_clips_json + export_json + verify.py"]
    F --> G{"步驟 4：實質異動比對<br/>(排除 generated_at 與 clip id)"}
    G -- 無實質異動 --> H["git checkout 還原時間戳檔案<br/>略過提交與部署"]
    G -- 有實質異動 --> I["步驟 5：原子備份至 Google Drive<br/>檢查遠端併發衝突後 git add / commit / push"]
    I --> J["GitHub Actions deploy-web.yml<br/>自動 typecheck / test / build / 部署 Pages"]
    H --> K["finally：os.sync() + runtime.unassign()<br/>自動退還 Colab GPU 運算單元"]
    I --> K
```

---

## 四、檔案異動清單與模組規格

> 本次實作**未修改**任何 `web/` 前端檔案及 `src/clips_*.py` 核心三軌演算法模組，所有雲端邏輯皆抽離至獨立腳本與專用 Notebook。

| 檔案路徑 | 異動類型 | 職責與內容摘要 |
| :--- | :---: | :--- |
| [scripts/cloud_clips_update.py](scripts/cloud_clips_update.py) | **新增** | 全雲端 5 步驟編排核心（共 17 個主要類別／函式與 CLI），對齊 `web/vite-plugin-local-clips.ts` 並加入分層軟連結、Preflight 預檢、驗證閘道、Drive SHA-256 原子備份、遠端併發衝突保護與 `GIT_ASKPASS` 安全推送。 |
| [notebooks/colab_clips_auto_sync.ipynb](notebooks/colab_clips_auto_sync.ipynb) | **新增** | 合法 nbformat v4 GPU Notebook（6 個 Code Cells），支援 Colab「全部執行」，完成 GPU 檢核、完整 Git 同步、分層軟連結、加速套件安裝、Secrets 載入、串流更新及 `finally` 自動關機。 |
| [tests/test_cloud_clips_update.py](tests/test_cloud_clips_update.py) | **新增** | 8 項離線 `pytest` 單元測試（以 `tmp_path` 與本機 bare Git repo 模擬全流程），驗證軟連結安全檢查、快照正規化、白名單隔離、PAT 遮罩與清理、無異動還原、實質推送、遠端 DB 衝突中止及 Notebook 結構。 |

### 4.1 `scripts/cloud_clips_update.py` 核心元件說明

- **環境與白名單常數**：
  - `DRIVE_CACHE_SUBDIRS = ("raw_html", "transcripts", "video_timelines", "scorebug_cache", "vlm_cache")`
  - `ALLOWED_ASR_MODES = ("voice_first", "targeted", "low_medium", "speech_pa", "full", "off")`
  - `ALLOWED_VLM_MODES = ("off", "blind_only", "upgrade_v3", "cv_only", "force")`
  - `DEFAULT_COMMIT_MSG = "chore(clips): Colab 雲端更新球員影片片段與 GameDay 網頁"`（`--run-data-sync-first` 則使用 `DEFAULT_SYNC_AND_CLIPS_COMMIT_MSG`，兩者皆不含 `[skip ci]`）
- **核心函式與類別**：
  - `CloudUpdateConfig` / `CloudUpdateResult` / `validate_config()`：封裝並驗證 `--since`（`YYYY-MM-DD`）、`asr_mode`、`vlm_mode` 與 `--match-ids`。
  - `setup_drive_cache_symlinks()`：檢核 `data/` 不可為 symlink（若為 symlink 立即拋錯），建立 Drive 快取子目錄並遷移本地缺少檔後建立分層軟連結。
  - `inspect_pending_media_videos()` & `check_preflight_media_readiness()`：唯讀查詢 `data/pirates.db`（`?mode=ro` + `PRAGMA foreign_keys = ON;`）檢查範圍內缺快取新片，命中 Drive 預載者跳過下載；需連網者先驗證 `YT_COOKIES_PATH`（呼叫 `scripts.export_yt_cookies.verify_cookies_file`）並以 `yt-dlp --simulate --no-warnings --no-playlist` 抽測。
  - `normalize_clips_json_text()` / `normalize_pirates_json_text()`：與 `web/vite-plugin-local-clips.ts` 等價之正規化快照比對（排除 `meta.generated_at` 與片段 `id`）。
  - `build_git_stage_targets()`：精準列舉 `data/pirates.db`、`web/public/data/player-clips.json`、`web/public/data/pirates.json`、`web/public/gameday`、`data/review_pages`、`data/player_clip_overrides.csv`（開啟 `include_data_sync_files=True` 時再納入 `data/海盜隊網頁標題.csv`、`data/youtube_videos.json`、`data/youtube_match_mapping_report.csv`、`data/youtube_manual_overrides.csv`）。
  - `git_auth_env()` & `sanitize_secret_text()`：建立 `0o700` 暫存 `GIT_ASKPASS` 腳本（透過 `GITHUB_PAT_FOR_ASKPASS` 環境變數傳遞，不寫入明文、結束 `finally` 刪除），所有子程序日誌皆過濾 Token 與 URL-encoded 形式。
  - `backup_outputs_to_drive()`：複用 `scripts/sync_colab_outputs.py` 之 `inspect_db_summary`、`validate_player_clips_json`、`atomic_copy_file`、`compute_sha256` 原子備份並校驗 SHA-256。
  - `check_remote_conflict_before_push()`：`git fetch` 比對 `base_head_sha` 與遠端最新 SHA；若遠端併發改動到 `data/pirates.db` 或白名單保護路徑即刻中止推送並保留 Drive 備份；若僅改動無關檔案則 `git pull --rebase` 後放行。
  - `run_cloud_clips_update()`：串接步驟 1～5、強制執行 `src/verify.py` 驗證閘道，支援 `--setup-symlinks-only`、`--dry-run`、`--no-git-push`、`--skip-yt-preflight`、`--skip-verify` 等 CLI 參數。

### 4.2 `notebooks/colab_clips_auto_sync.ipynb` Cell 結構

1. **Cell 1（GPU 檢查）**：執行 `nvidia-smi` 與 `torch.cuda.is_available()`，確認 T4 / L4 GPU 與 VRAM。
2. **Cell 2（Drive 掛載與完整 Git 初始化）**：掛載 `/content/drive`；完整歷史 `git clone` / `reset --hard origin/main` 至 `/content/workspace`（移除任何舊版頂層 `data` symlink，且不使用 `--depth 1`）；呼叫 `cloud_clips_update.py --setup-symlinks-only` 建立 5 個快取軟連結並統計 Drive 預載影音與快取數量。
3. **Cell 3（安裝 GPU 加速套件）**：安裝 `faster-whisper`、`rapidocr-onnxruntime`、`onnxruntime-gpu`、`nvidia-cublas-cu12`、`nvidia-cudnn-cu12`、`google-genai`、`yt-dlp` 等依賴，檢查 `ffmpeg`、JS runtime（`deno` / `node`）、`CUDAExecutionProvider` 與 `ctranslate2`。
4. **Cell 4（載入 Secrets 與最佳環境變數）**：安全讀取 `GEMINI_API_KEY` 與 `GITHUB_PAT`（不印出原文）；設定 `WHISPER_MODEL=large-v3-turbo`、`WHISPER_DEVICE=cuda`、`WHISPER_COMPUTE_TYPE=float16`、`WHISPER_USE_BATCHED=0`、`CLIPS_VIDEO_CACHE_DIR`、`CLIPS_AUDIO_CACHE_DIR`、`CLIPS_TMP_MEDIA_DIR=/content/tmp_clips_media`；注入 CUDA 12 `LD_LIBRARY_PATH`；自動驗證 Drive `data/cookies.txt` 並做 Gemini Tier 1 連通性快速自檢。
5. **Cell 5（一鍵更新與自動釋放 GPU）**：可調參數區含 `SINCE_DATE`、`MATCH_IDS`、`VIDEO_ID`、`ASR_MODE`、`VLM_MODE`、`RUN_DATA_SYNC_FIRST`、`DISCOVER_NEW_LEAGUES`、`FORCE_REALIGN`、`AUTO_GIT_PUSH`、`DRY_RUN`、`SKIP_YT_PREFLIGHT`、`AUTO_SHUTDOWN_GPU`、`SHUTDOWN_ON_ERROR`；以 `try ... finally` 串流執行 `scripts/cloud_clips_update.py` 並確保 `os.sync()` 與 `runtime.unassign()`。
6. **Cell 6（手動備援關機）**：僅於關閉自動關機進行除錯後手動釋放 GPU。

---

## 五、Colab Secrets 與上雲使用指引

### 1. 設定 Colab Secrets（左側欄 🔑 密鑰）

| Secret 名稱 | 必要性 | 設定說明 |
| :--- | :---: | :--- |
| `GEMINI_API_KEY` | 建議必填 | Google Gemini API Tier 1 金鑰，供軌道 C（`blind_only`）視覺定位使用。 |
| `GITHUB_PAT` | 自動推送必填 | 建議使用 GitHub Fine-grained PAT：<br/>• **Repository access**：僅選取 `chinlinkao/taichung-pirates-analytics-mwg`<br/>• **Repository permissions**：僅開啟 `Contents: Read and write`（其餘全部 `No access`） |

### 2. YouTube 新片下載備援（選填）

- 若當週有**尚未預載**至 Google Drive（`pirates_baseball/videos/` 或 `audios/`）的全新賽事影片，請先於本機透過 `scripts/export_yt_cookies.py` 匯出並驗證 `cookies.txt`，上傳至 Google Drive 的 `MyDrive/pirates_baseball/data/cookies.txt`。

### 3. 首次雲端驗證步驟建議

1. 先將新增的 [cloud_clips_update.py](scripts/cloud_clips_update.py)、[colab_clips_auto_sync.ipynb](notebooks/colab_clips_auto_sync.ipynb) 與 [test_cloud_clips_update.py](tests/test_cloud_clips_update.py) 推送至 GitHub `main`。
2. 在 Google Colab 開啟 `notebooks/colab_clips_auto_sync.ipynb`（選擇 **T4 GPU**），設定好 `GEMINI_API_KEY` 與 `GITHUB_PAT`。
3. 首次試跑建議先將 Cell 5 參數設為 `AUTO_GIT_PUSH = False` 執行一次，確認分層軟連結、Preflight、`clips_pipeline.py`、`export_pbp_review.py --all`、`verify.py` 與 Drive 備份皆正常無誤。
4. 確認無誤後改回 `AUTO_GIT_PUSH = True`，往後只需點擊「執行階段 → 全部執行」即可全自動完成定位、上線部署與關機。

---

## 六、驗證與測試結果

以下檢查皆於最後一次程式碼修改完成後實際執行並全數通過：

| 驗證項目 | 執行指令 | 實測結果 |
| :--- | :--- | :--- |
| 雲端更新編排單元測試 | `.venv\Scripts\python.exe -m pytest tests/test_cloud_clips_update.py -v` | **8 passed**（覆蓋分層軟連結、快照正規化、白名單隔離、PAT 遮罩與清理、bare repo 無異動／實質推送／遠端 DB 衝突攔截、Notebook 結構） |
| 既有影片管線單元測試 | `.venv\Scripts\python.exe -m pytest tests\test_asr_half_anchor.py tests\test_clips_p1.py tests\test_vlm_fallback.py tests\test_youtube_match.py` | **47 passed** |
| Notebook JSON 合法性 | `.venv\Scripts\python.exe -m json.tool notebooks\colab_clips_auto_sync.ipynb \| Out-Null` | **exit code 0**（合法 nbformat v4 JSON） |
| 本機 Dry-Run 演練 | `.venv\Scripts\python.exe scripts\cloud_clips_update.py --dry-run --no-git-push --skip-yt-preflight --since 2026-11-01` | 正常輸出 5 步驟指令預覽與 Preflight 統計（範圍內 14 支影片、缺 Scorebug 0、缺 ASR 4），狀態 `dry_run` |
| 核心資料庫驗算閘道 | `.venv\Scripts\python.exe src\verify.py` | **`[SUCCESS] 所有關鍵驗算全數通過！`**（僅既有 2 項未開賽空名冊/空賽程警告） |
| 靜態 JSON 匯出檢查 | `.venv\Scripts\python.exe src\export_json.py` | 成功匯出 `web\public\data\pirates.json`（415.43 KB），經比對僅時間戳差異後已執行 `git checkout -- web/public/data/pirates.json` 保持工作區乾淨 |
