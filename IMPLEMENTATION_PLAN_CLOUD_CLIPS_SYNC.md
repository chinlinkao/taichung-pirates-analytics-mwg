# 全雲端「更新影片片段與 GameDay 網頁」實行計畫與改動總覽 v2 (IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md)

> **更新日期**：2026-12-09  
> **適用環境**：Google Colab（T4 / L4 GPU）＋ Google Drive（含 Meta Muse 上傳目錄）＋ GitHub Actions / GitHub Pages  
> **核心目標**：將本機開發模式點擊「🎬 更新影片片段」（`web/vite-plugin-local-clips.ts`）的完整 5 步驟流程遷移至全雲端執行，同時整合 Meta Muse 已下載至 Google Drive `yt_daily_job/cloud_sync_upload` 的待處理比賽影片、支援官網尚無文字紀錄時先用 GPU 預熱快取，並落地 7 項邊界風險加固規格。

---

## 一、已確認之設計決策（v2 升級）

1. **對齊最新版本三軌影片辨識邏輯**：
   - Notebook 每次執行皆 `git reset --hard origin/main` 取得最新程式碼，並呼叫 `src/clips_pipeline.py`（預設 `--asr-mode voice_first` + `large-v3-turbo` `float16` + `RapidOCR CUDA` + `--vlm-mode blind_only` `v3` Interactions API），完整套用 `ade6420` / `b773f5f` / `b6600a9` 等最新三軌最佳化，且支援透傳 `--upgrade-asr-model`、`--vlm-model` 與 `--no-vlm-opencv-refine`。
   - **零入侵原則**：完全不修改 `src/clips_*.py`、`src/match_events.py` 與 `web/` 前端程式碼，保留本機開發與現有測試穩定性。
2. **整合 Meta Muse Google Drive 影片源（`MyDrive/yt_daily_job/cloud_sync_upload`）**：
   - Muse 下載器產出的檔名為 `{YYYY-MM-DD}_{video_id}.mp4`，與 `src/clips_scorebug.py` 原生預期之 `{video_id}.mp4` 不同。
   - 解法：於 Colab 本機 SSD（**獨立於 `CLIPS_TMP_MEDIA_DIR` 之外**，避免遭 `clips_pipeline.py` 結尾清除）建立「**零複製軟連結快取池**」，優先掃描 `yt_daily_job/cloud_sync_upload` 與 `pirates_baseball/videos`，解析出 `video_id` 後映射 `{video_id}.mp4 -> Drive 原檔` 並注入 `CLIPS_VIDEO_CACHE_DIR`，不搬移大檔即可讓軌道 A / B / C 與 Preflight 100% 命中。
3. **處理範圍與原檔處置預設**：
   - `MUSE_SCOPE_MODE = "muse_only"`（預設）：自動比對 `yt_daily_job/cloud_sync_upload` 內影片對應之 DB 已完賽且含逐球文字場次（`--match-ids`），達成 **100% 零 `yt-dlp` 連網下載**；需要全季掃描時可切換為 `"since_all"`。
   - `MUSE_ARCHIVE_MODE = "keep"`（預設）：完全唯讀不動 Muse 上傳目錄原檔（另提供 `"move_to_processed"` 移至 `yt_daily_job/cloud_sync_processed/` 與 `"move_to_videos"` 移轉正規化至 `pirates_baseball/videos/{video_id}.mp4`）。
4. **官網尚無文字紀錄影片之 GPU 預熱快取（`PRECACHE_UNPUBLISHED_VIDEOS = True`）**：
   - 當 Muse 已下載影片但官網尚未上傳 Boxscore / 逐打席文字（或 `match_videos` 尚未綁定）時，**不跳過浪費 GPU**，而是先以 Colab GPU 產出與 `clips_pipeline.py` 100% 相容的 `data/video_timelines/{video_id}.json` 與 `data/transcripts/{video_id}.json` 存入 Google Drive 快取目錄（**不動 `pirates.db`、不送空 Commit、不歸檔原檔**）。
   - 待隔日官網補齊文字紀錄後再次執行，即可直接命中快取秒速完成對齊與發布。
5. **自動發布與安全退還 GPU**：
   - Commit 訊息嚴禁包含 `[skip ci]`，確保推送後觸發 `.github/workflows/deploy-web.yml` 部署 GitHub Pages。
   - Cell 5 `finally` 區塊先執行 `os.sync()` → `drive.flush_and_unmount()` → `time.sleep(5)` → `runtime.unassign()`，且預設 `SHUTDOWN_ON_ERROR = False`（異常保留現場除錯，完整遮罩日誌亦已落盤至 Drive `logs/`）。

---

## 二、7 項雲端邊界風險加固總表（已全部實作）

| 加固項目 | 風險問題 | 實作機制 |
| :--- | :--- | :--- |
| **1. FUSE 緩衝區防截斷** | `os.sync()` 不等 Drive FUSE 背景上傳，`runtime.unassign()` 可能截斷備份 | `colab_clips_auto_sync.ipynb` Cell 5 / 6 在 `unassign()` 前依序執行 `os.sync()`、`drive.flush_and_unmount()`、`sys.stdout.flush()` 與 `time.sleep(5)` |
| **2. Drive 日誌持久化** | 異常斷線會遺失最後 Traceback | `cloud_clips_update.py` 新增 `--log-file` 與 `RunLogger`（含 `sanitize_secret_text` 遮罩 + `os.fsync()`）；Cell 5 導向 `MyDrive/pirates_baseball/logs/` 且預設 `SHUTDOWN_ON_ERROR = False` |
| **3. Cookies 唯讀隔離** | `yt-dlp` 會回寫 `--cookies` 原檔，可能污染 Drive 檔案 | `prepare_working_cookies_file()` 驗證後複製至獨立本機暫存 `0o600` 工作副本（於 `finally` 刪除），確保 Drive `data/cookies.txt` 唯讀不被改寫 |
| **4. Git Author 身分注入** | 全新 Colab 容器無 `~/.gitconfig`，`rebase`/`commit` 會失敗 | `ensure_git_identity()` 於 **步驟 1 前** 與 **步驟 5 提交前** 自動檢查並補齊 local `user.name` / `user.email` |
| **5. FUSE I/O 耗時監控** | `export_pbp_review.py --all` 讀數百份 HTML 可能受 FUSE 延遲影響 | 記錄並輸出各步驟 `step_timings` 與 `data/raw_html/matches` 檔案數量 |
| **6. SQLite WAL 收斂** | `.db-wal` 未收斂可能導致備份或 `git add` 遺漏交易 | `finalize_sqlite_for_git()` 於 **步驟 4 比對前** 與 **步驟 5 備份／`git add` 前** 執行 `PRAGMA wal_checkpoint(TRUNCATE);`（不跑 `VACUUM` 以免膨脹 binary diff） |
| **7. CUDA 靜默降級防護** | `onnxruntime-gpu` 缺依賴時會靜默退回 `CPUExecutionProvider` | Cell 4 注入 `LD_LIBRARY_PATH` 後即時複檢並印出 `[CRITICAL WARN]`；Cell 5 預設 `--require-gpu-provider` 於 Preflight 提早中止提醒 |

---

## 三、更新後系統資料流

```mermaid
flowchart TD
    M["Meta Muse VM<br/>下載比賽影片"] --> U["Google Drive<br/>MyDrive/yt_daily_job/cloud_sync_upload<br/>({YYYY-MM-DD}_{video_id}.mp4)"]
    V["Google Drive 既有快取<br/>MyDrive/pirates_baseball/videos & audios"] --> P
    A["Colab GPU (T4 / L4)<br/>/content/workspace (本機 SSD)"] --> B["步驟 1：ensure_git_identity + git pull --rebase<br/>取得最新 pirates.db (選用 RUN_DATA_SYNC_FIRST)"]
    B --> P["步驟 0：建立本機 SSD 零複製軟連結池<br/>/tmp/pirates_video_pool_*/{video_id}.mp4"]
    U --> P
    P --> D["Preflight 檢查<br/>CUDAExecutionProvider 檢查 + Muse DB 分類診斷<br/>+ (僅真實缺檔時) 0o600 Cookies 隔離 & yt-dlp 預檢"]
    D --> E["步驟 2：src/clips_pipeline.py<br/>最新版三軌 GPU 辨識"]
    E --> PW["GPU 預熱快取 (PRECACHE_UNPUBLISHED_VIDEOS=True)<br/>尚無官網文字之 Muse 影片先產出<br/>video_timelines & transcripts 存 Drive（不動 DB）"]
    PW --> F["步驟 3：export_pbp_review --all (含耗時監控)<br/>+ export_clips_json + export_json + verify.py"]
    F --> G{"步驟 4：WAL TRUNCATE 收斂<br/>+ 實質異動比對"}
    G -- 無實質異動 --> H["還原時間戳檔案，略過提交"]
    G -- 有實質異動 --> I["步驟 5：WAL 收斂 + SHA-256 原子備份至 Drive<br/>+ 遠端併發保護 + GIT_ASKPASS 推送 main<br/>+ (選用) Muse 影片歸檔"]
    I --> J["GitHub Actions deploy-web.yml<br/>自動部署 GitHub Pages"]
    H --> K["finally：Drive logs 落盤 + os.sync()<br/>+ drive.flush_and_unmount() + sleep(5) + runtime.unassign()"]
    I --> K
```

---

## 四、檔案異動清單

| 檔案路徑 | 職責與內容摘要 |
| :--- | :--- |
| [scripts/cloud_clips_update.py](scripts/cloud_clips_update.py) | 實作 Muse 檔名解析與零複製軟連結池、`muse_only` 範圍鎖定、`precache_unpublished_videos()` 無文字 GPU 預熱快取、3 種歸檔模式、三軌新參數透傳，以及 `RunLogger`、`prepare_working_cookies_file`、`ensure_git_identity`、`finalize_sqlite_for_git`、`check_gpu_provider_readiness` 等 7 項加固邏輯。 |
| [notebooks/colab_clips_auto_sync.ipynb](notebooks/colab_clips_auto_sync.ipynb) | 合法 nbformat v4 GPU Notebook：Cell 2 盤點 `yt_daily_job/cloud_sync_upload` 影片、Cell 4 強化 CUDA 12 / `CUDAExecutionProvider` 自檢、Cell 5 整合 Muse 參數、`--log-file`、`--require-gpu-provider`、`SHUTDOWN_ON_ERROR=False`，Cell 5/6 加入 `drive.flush_and_unmount()` 安全關機。 |
| [tests/test_cloud_clips_update.py](tests/test_cloud_clips_update.py) | 共 16 項離線 `pytest` 單元測試（涵蓋 Muse 軟連結池與 `find_cached_video` 命中、場次分類、無文字預熱快取相容性與冪等重跑、3 種歸檔模式、新鮮 repo Git 身分注入、Cookie 唯讀隔離、WAL 收斂、`--log-file` 遮罩與 Notebook v2 結構）。 |
| [IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md](IMPLEMENTATION_PLAN_CLOUD_CLIPS_SYNC.md) | 同步更新為 v2 架構與維運手冊。 |

---

## 五、Colab Secrets 與 Cookies 防失效指引

### 1. Colab Secrets（左側欄 🔑 密鑰）
- `GEMINI_API_KEY`：Google Gemini API Tier 1 金鑰（軌道 C 盲區視覺定位）。
- `GITHUB_PAT`：Fine-grained PAT（僅授權 `chinlinkao/taichung-pirates-analytics-mwg` 之 `Contents: Read and write`）。

### 2. YouTube Cookies 無痕匯出防失效指引（僅非 Muse 缺檔需連網下載時）
1. 在本機開啟瀏覽器**無痕視窗**並登入 YouTube。
2. 開啟 `https://www.youtube.com/robots.txt`，匯出 Netscape 格式 `cookies.txt`。
3. **直接關閉無痕視窗（切勿點擊登出）**，避免 Session 刷新作廢。
4. 上傳至 Google Drive 的 `MyDrive/pirates_baseball/data/cookies.txt`（程式執行時只讀原檔並複製為本機 `0o600` 工作副本）。

---

## 六、驗證與測試結果

以下檢查皆於最後一次程式碼修改完成後實際執行並全數通過：

| 驗證項目 | 執行指令 | 實測結果 |
| :--- | :--- | :--- |
| 雲端更新與 Muse 整合測試 | `.venv\Scripts\python.exe -m pytest tests/test_cloud_clips_update.py -v` | **16 passed**（覆蓋 Muse 零複製軟連結池、場次分類、無文字預熱快取、3 種歸檔模式、Git 身分注入、Cookie 隔離、WAL 收斂、日誌遮罩、bare repo 推送與衝突攔截、Notebook v2 結構） |
| 三軌影片辨識核心測試 | `.venv\Scripts\python.exe -m pytest tests/test_asr_half_anchor.py tests/test_clips_p1.py tests/test_vlm_fallback.py tests/test_youtube_match.py -v` | **47 passed**（確認零回歸） |
| Notebook JSON 合法性 | `.venv\Scripts\python.exe -m json.tool notebooks/colab_clips_auto_sync.ipynb \| Out-Null` | **exit code 0**（合法 nbformat v4 JSON） |
| 本機 Dry-Run 演練 | `.venv\Scripts\python.exe scripts/cloud_clips_update.py --dry-run --no-git-push --skip-yt-preflight --since 2026-11-01 --muse-scope-mode since_all` | 正常輸出 5 步驟指令預覽與 Preflight 統計（範圍內 14 支影片、缺 Scorebug 0、缺 ASR 4），狀態 `dry_run` |
| 核心資料庫驗算閘道 | `.venv\Scripts\python.exe src/verify.py` | **`[SUCCESS] 所有關鍵驗算全數通過！`**（僅既有 2 項未開賽空名冊/空賽程警告） |
| 靜態 JSON 匯出檢查 | `.venv\Scripts\python.exe src/export_json.py` | 成功匯出 `web\public\data\pirates.json`（415.54 KB），經比對僅時間戳差異後已執行 `git checkout -- web/public/data/pirates.json` 保持工作區乾淨 |
