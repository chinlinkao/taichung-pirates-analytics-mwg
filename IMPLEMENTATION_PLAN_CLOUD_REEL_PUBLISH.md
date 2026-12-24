# 雲端剪輯上傳 YT 並自動登記個人精華清單實行計畫 (IMPLEMENTATION_PLAN_CLOUD_REEL_PUBLISH.md)

> **更新日期**：2026-12-24  
> **版本狀態**：v1.0（已確認全部 5 項需求，待核准動工）  
> **適用環境**：Vanilla TypeScript 前端（Vite 6 / MWG 1.0）＋ Python 3.11+ 三棲發布引擎 ＋ GitHub Actions ＋ Google Colab ＋ Google Drive API v3 / YouTube Data API v3 ＋ GitHub Pages  
> **核心目標**：在「精華剪輯車與配方匯出」頁面新增 **「☁️ 雲端剪輯上傳 YT」** 按鈕，打通「網頁挑片組裝配方 → 雲端環境自動剪輯成片 → 上傳至 YouTube（預設 `unlisted` 並加入 `"Pirates Player Reels"` 播放清單）→ 登記至 `config/player_reels.yaml` 個人精華清單 → 重建公開索引與隱私稽核 → 部署 GitHub Pages」之完整端對端閉環。

---

## 一、已確認之需求與設計決策（5 項全數鎖定）

| 編號 | 決策面向 | 已確認方案 |
| :--- | :--- | :--- |
| 1 | **按鈕文案與位置** | 文案鎖定為 **`☁️ 雲端剪輯上傳 YT`**，置於「精華剪輯車與配方匯出」頁面（`web/src/components/reel-cart.ts`）匯出操作列右側；空車時自動 `disabled`。 |
| 2 | **雙雲端通道範圍** | **同時建置**兩條雲端執行通道，共用同一套 Python 三棲發布引擎 `scripts/publish_player_reel.py`：<br>• **通道 A — GitHub Actions 全自動工作流**（`.github/workflows/build-player-reel.yml`）：直接複用專案既有 Secrets（`GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`GOOGLE_REFRESH_TOKEN`、`YOUTUBE_REFRESH_TOKEN`、`GDRIVE_HIGHLIGHTS_FOLDER_ID`），免設額外密鑰，貼上前端複製的精簡 `recipe_json` 即可無人值守完成剪輯、上傳 YT、登記個人精華清單並部署網站。<br>• **通道 B — Google Colab 雲端剪輯 Notebook**（`notebooks/colab_player_reel_publish.ipynb`）：支援 `drive.mount("/content/drive")` 直讀切片、免費 T4/L4 GPU 硬體編碼加速（`--hwaccel auto` / `h264_nvenc`）、同步備份 `.mp4` 至 Google Drive `MyDrive/pirates_baseball/outputs/reels/`，以及自動推送登記與部署。 |
| 3 | **跨球員合輯登記策略** | • **單一球員配方（`scope = "player"`）**：直接登記至該 `player_uid` 底下（「🏆 年度個人精華」）。<br>• **跨球員合輯（`scope = "mixed"`）**：預設採 `all_participants` 策略，**同時登記至所有實際剪入切片的參與球員個人精華清單**（嚴格排除 `coach_pitch_888` 與任何含「教練拋打」之佔位紀錄）。 |
| 4 | **未成年隱私處理** | • YouTube 影片（預設 `unlisted`）保留使用者填入的原始標題。<br>• 寫入公開 `config/player_reels.yaml`（將進入 Git 並同步至公開網站）前，透過 `sanitize_public_reel_title()` 自動偵測並將本機名冊中的真實姓名替換為遮罩名（如 `高〇展`），同時移除任何禁用路徑字詞。<br>• 前端標題欄位旁與雲端面板同步提示「若要公開登記至個人精華清單，建議使用遮罩名」。<br>• 提交前強制通過 `scripts/check_privacy_hygiene.py`。 |
| 5 | **YouTube 隱私與播放清單** | • 預設隱私狀態為 **`unlisted`**（不公開，僅有連結者可觀看；觸發時可切換 `private` / `public`），分類固定 `17`（Sports），自動嵌入合規 YouTube 章節區塊。<br>• **預設加入 `"Pirates Player Reels"` 播放清單**：若環境變數 `YOUTUBE_PLAYER_REELS_PLAYLIST_ID` 或 `--playlist-id` 已提供則直接使用該 ID；否則透過 YouTube Data API v3 `playlists.list(mine=True)` 依名稱 `"Pirates Player Reels"` 查找，不存在時自動以 `playlists.insert` 建立 `unlisted` 播放清單再將影片加入（亦保留 `--playlist-title` 與 `--no-playlist` 參數供彈性覆寫）。 |

---

## 二、整體系統架構與資料流

```mermaid
flowchart TD
    UI["網頁：精華剪輯車與配方匯出\n點擊「☁️ 雲端剪輯上傳 YT」"] --> Panel["展開內嵌雲端執行面板\n自動產生並複製精簡 recipe_json"]
    Panel --> ChA["通道 A：GitHub Actions\nbuild-player-reel.yml\n(複用既有 Secrets・免設額外密鑰)"]
    Panel --> ChB["通道 B：Google Colab\ncolab_player_reel_publish.ipynb\n(支援 T4/L4 GPU + Drive 成片備份)"]

    ChA --> Engine["三棲共用發布引擎\nscripts/publish_player_reel.py"]
    ChB --> Engine

    Engine --> S1["1. 動態重建 private_clip_catalog.json\n(Colab: Drive 掛載 / Actions: offline 側車 + GDriveAPIBackend)"]
    S1 --> S2["2. 執行精華剪輯\ntools/player_reel/assembler.py\n(.mp4 + .chapters.txt + .report.json)"]
    S2 --> S3["3. YouTube Data API v3 續傳上傳\nupload_video_to_youtube (預設 unlisted + 章節)"]
    S3 --> S3b["3b. ensure_youtube_playlist('Pirates Player Reels')\n+ add_video_to_playlist"]
    S3b --> S4["4. 登記個人精華清單\nregister_player_reel → config/player_reels.yaml\n(yt_id 冪等去重 + 真名遮罩淨化)"]
    S4 --> S5["5. 重建公開索引 & 隱私稽核\nbuild_highlights_index.py --offline-public-only\ncheck_privacy_hygiene.py"]
    S5 --> S6["6. git commit & push main\n→ deploy-web.yml 部署 GitHub Pages"]
    S6 --> Web["網站「精華影音剪輯」→\n🏆 年度個人精華 立即顯示成片卡片"]
```

---

## 三、核心技術細節與盤點解法

### 1. 雲端環境動態重建 `data/private_clip_catalog.json`（不進 Git，守住隱私紅線）
- `data/private_clip_catalog.json` 依未成年隱私規範被 `.gitignore` 排除，雲端環境（GitHub Actions / Colab）無法直接從 Git 取得。
- 經盤點 `scripts/build_highlights_index.py`，Git 倉庫已納入重建所需之公開／結構化來源：`data/pirates.db`、`data/gemini_manifests/`、`data/highlight_videos.json` 與 `data/segment_durations_manifest.json`。
- 因此 `scripts/publish_player_reel.py` 會在找不到 `data/private_clip_catalog.json`（或指定 `--rebuild-catalog`）時於執行期自動動態重建，**僅留存於當次暫存空間，絕不提交至 Git**：
  - **GitHub Actions（通道 A）**：呼叫 `build_highlights_index(..., storage_mode="offline")` 產生私有總表，實際抓片由 `GDriveAPIBackend` 透過 Google Drive API v3 串流讀取；並強化 `GDriveAPIBackend._resolve_entry()`：
    - 若 `rel_path` 為 `mp4_segments/<filename>` 且 `mp4_segments/` 子目錄找不到該檔（例如尚未收攏的型態 B 場次），自動回退檢查場次根目錄 `<folder_name>/<filename>`。
    - 若 `rel_path` 為 `uploaded/<folder>.mp4` 且精準檔名不存在，於 `uploaded/` 子目錄自動尋找第一支符合 `is_main_highlight_video_filename()` 的主影片。
  - **Google Colab（通道 B）**：掛載 Drive 後使用 `--storage local --local-root /content/drive/MyDrive/pirates_baseball/highlights` 直讀切片，並將快取與轉碼暫存目錄指向本機高速 SSD `--cache-dir /content/reel_cache`（避開 Drive FUSE 隨機讀寫瓶頸）；成片產出後才透過 `--copy-output-to /content/drive/MyDrive/pirates_baseball/outputs/reels` 單次複製備份回雲端硬碟。

### 2. Linux 雲端容器中文字型與 `Pillow` 依賴
- `tools/player_reel/graphics.py` 渲染片頭卡、Lower-Third 字幕與片尾統計卡需要 `Pillow` 與繁體中文字型。
- 目前 `requirements-highlights.txt` 尚未列出 `Pillow`，且 Ubuntu 容器預設無繁體中文字型（會退化成點陣字體造成方塊／亂碼）。
- 解法：
  1. `requirements-highlights.txt` 補上 `Pillow>=10.0.0`。
  2. GitHub Actions 與 Colab 環境皆安裝系統套件 `ffmpeg` 與 `fonts-noto-cjk`。
  3. `config/reel_presets.yaml` 的 `font_candidates` 補齊常見 Ubuntu / Debian Noto Sans CJK 路徑（Bold 與 Regular 備援）。

### 3. YouTube `"Pirates Player Reels"` 播放清單自動查找與建立
- 於 `src/highlights_sync.py` 新增共用 helper `ensure_youtube_playlist(youtube_service, title="Pirates Player Reels", privacy_status="unlisted", description="") -> Optional[str]`：
  1. 以 `youtube_service.playlists().list(part="snippet,status", mine=True, maxResults=50, pageToken=...)` 分頁掃描目前授權頻道底下的播放清單。
  2. 精準比對 `snippet.title.strip() == title.strip()`；若已存在直接回傳其 `playlist_id`。
  3. 若不存在則呼叫 `youtube_service.playlists().insert(part="snippet,status", body=...)` 建立隱私狀態為 `privacy_status`（預設 `unlisted`）之播放清單，並回傳新 `playlist_id`。
  4. 若 API 失敗（例如配額限制或權限不足），僅印出 `[WARN]` 並回傳 `None`，**絕不中斷影片上傳結果回傳與 `config/player_reels.yaml` 登記流程**。
- `publish_player_reel.py` 解析順序：
  1. `--no-playlist` → 略過加入播放清單。
  2. `--playlist-id` 或環境變數 `YOUTUBE_PLAYER_REELS_PLAYLIST_ID` 有值 → 直接使用該 ID 呼叫既有 `add_video_to_playlist()`。
  3. 否則呼叫 `ensure_youtube_playlist(youtube_service, title=args.playlist_title, privacy_status=args.privacy)`（`--playlist-title` 預設 `"Pirates Player Reels"`）後加入播放清單。

### 4. `config/player_reels.yaml` 結構與冪等登記契約
- 單筆條目嚴格對齊前端 `web/src/types/highlights.ts` 的 `PlayerReelEntry`：
  ```yaml
  # 年度個人精華成片登記表（選填，匯入公開索引 players[uid].reels[]）
  # 僅存放公開資訊（禁止填入真實姓名或本機/雲端路徑）
  version: 1
  reels:
    "高〇展_2015-10":
      - title: "高〇展三振合輯"
        season: 2026
        yt_id: "AbCdEfGhIjK"
        created_at: "2026-12-24"
        description: "7 球精華・1:45・Showcase 16:9"
  ```
- 登記規則：
  - **目標球員集合**：
    - `scope == "player"`：`[recipe.player_uid]`。
    - `scope == "mixed"` 且 `mixed_policy == "all_participants"`：取 `placed_clips` 中所有不重複 `player_uid`（排序保持穩定；若無 `placed_clips` 則退回 `selected_clips`）。
    - 全程透過 `is_coach_pitch_player()` 排除 `coach_pitch_888` 及任何含「教練拋打」紀錄。
  - **冪等去重**：同 `player_uid` 下若已存在相同 `yt_id`，原地更新其 metadata；新紀錄一律插入該球員清單**首位**（最新成片優先顯示）。
  - **原子寫入**：寫入同目錄 `.player_reels.yaml.tmp.{pid}` 後執行 `os.replace()`，保留頂部公開隱私提醒註解與 `version: 1`。

---

## 四、預計新增與修改檔案清單

### A. 依賴、字型與儲存後端
- **[MODIFY]** [requirements-highlights.txt](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/requirements-highlights.txt)
  - 新增 `Pillow>=10.0.0`。
- **[MODIFY]** [reel_presets.yaml](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/config/reel_presets.yaml)
  - 於 `font_candidates` 補齊以下 Ubuntu / Debian 繁體中文字型候選路徑：
    - `/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc`
    - `/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc`
    - `/usr/share/fonts/opentype/noto/NotoSansCJKtc-Bold.otf`
    - `/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc`
- **[MODIFY]** [storage.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/tools/player_reel/storage.py)
  - 強化 `GDriveAPIBackend._resolve_entry(folder_name, rel_path)`：
    - `mp4_segments/<filename>` 缺檔時回退查詢 `<folder_name>/<filename>`（相容未收攏之型態 B 場次）。
    - `uploaded/<folder>.mp4` 精準檔名不存在時，於 `uploaded/` 子目錄尋找第一支符合 `is_main_highlight_video_filename()` 的主影片。

---

### B. YouTube 播放清單輔助與個人精華登記引擎
- **[MODIFY]** [highlights_sync.py](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/src/highlights_sync.py)
  - 新增共用函式：
    ```python
    def ensure_youtube_playlist(
        youtube_service: Any,
        title: str,
        privacy_status: str = "unlisted",
        description: str = "",
    ) -> Optional[str]:
        ...
    ```
    支援分頁列舉 `mine=True` 精準比對標題、不存在時自動建立、異常降級印出 `[WARN]` 回傳 `None`。
- **[NEW]** `tools/player_reel/registry.py`
  - `sanitize_public_reel_title(title: str, roster: Optional[RosterRegistry] = None) -> str`：替換已知真名為遮罩名並清除禁用路徑字詞（`G:\`、`C:\`、`gdrive:`、`drive_file_id` 等）。
  - `derive_reel_season(clips: Sequence[ClipRecord], fallback_year: Optional[int] = None) -> int`：取實際剪入切片之最新球季年份。
  - `build_reel_youtube_description(recipe: ReelRecipe, report: BuildReport, chapters_text: str) -> str`：組裝說明欄；若 `report.chapters_valid_for_youtube` 為 `True` 且章節文字非空，呼叫 `tools.player_reel.chapters.upsert_chapter_block()` 嵌入標準 YouTube 章節區塊。
  - `register_player_reel(...) -> dict[str, Any]`：執行原子寫入 `config/player_reels.yaml`、`yt_id` 冪等去重、`scope="mixed"` 預設 `all_participants` 登記與教練拋打排除。
- **[NEW]** `scripts/publish_player_reel.py`
  - 三棲（本機 / Colab / GitHub Actions）一鍵發布 CLI 腳本。
  - **配方輸入（三擇一）**：`--recipe <path>`、`--recipe-json '<json>'`、`--recipe-b64 '<base64>'`。
  - **完整 CLI 旗標**：
    - 儲存與剪輯：`--storage auto|local|rclone|gdrive_api`、`--local-root`、`--gdrive-folder-id`、`--cache-dir`、`--hwaccel none|auto|nvenc|videotoolbox`、`--workers`、`--output`、`--copy-output-to <dir>`、`--rebuild-catalog`
    - YouTube 上傳與播放清單：`--privacy unlisted|private|public`（預設 `unlisted`）、`--playlist-id`（預設讀取 `YOUTUBE_PLAYER_REELS_PLAYLIST_ID`）、`--playlist-title`（預設 `"Pirates Player Reels"`）、`--no-playlist`、`--skip-upload`
    - 清單登記與索引：`--register` / `--no-register`（預設 `--register`）、`--register-mixed all_participants|none`（預設 `all_participants`）、`--player-reels`（預設 `config/player_reels.yaml`）、`--rebuild-public-index` / `--no-rebuild-public-index`（預設 `--rebuild-public-index`）
    - 除錯與輸出：`--dry-run`、`--summary-json <path>`（輸出 `video_id`、`youtube_url`、`playlist_id`、`playlist_title`、`registered_uids`、`public_title`、`duration_s`、`included_clips`、`output_path` 供 Step Summary 與 Colab 卡片顯示）。
  - 複用 `src.highlights_sync.build_drive_and_youtube_services(need_drive=False, need_youtube=True)`、`upload_video_to_youtube()`、`ensure_youtube_playlist()`、`add_video_to_playlist()`。

---

### C. 雙雲端通道
- **[NEW]** `.github/workflows/build-player-reel.yml`
  - `workflow_dispatch` 輸入參數：
    - `recipe_json`（string, required）：前端一鍵複製之精簡 ReelRecipe v1.1 JSON。
    - `privacy_status`（choice: `unlisted` / `private` / `public`, default `unlisted`）。
    - `register_to_list`（boolean, default `true`）：上傳後登記個人精華清單並自動部署網站。
    - `register_mixed_policy`（choice: `all_participants` / `none`, default `all_participants`）。
    - `playlist_title`（string, default `"Pirates Player Reels"`）。
    - `dry_run`（boolean, default `false`）：僅驗證配方與雲端切片可用性，不實際上傳與推送。
  - 與 `update-data.yml`、`sync-highlights.yml` 共用 `concurrency: { group: "data-pipeline", cancel-in-progress: false }`。
  - 主要步驟：
    1. Checkout `main` ＋ Setup Python 3.12（啟用 pip cache）。
    2. `sudo apt-get update && sudo apt-get install -y ffmpeg fonts-noto-cjk`。
    3. `pip install -r requirements-crawler.txt -r requirements-highlights.txt`。
    4. 驗證必要 Secrets：`GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`GOOGLE_REFRESH_TOKEN`、`GDRIVE_HIGHLIGHTS_FOLDER_ID`（選填 `YOUTUBE_REFRESH_TOKEN`、`YOUTUBE_PLAYER_REELS_PLAYLIST_ID`）。
    5. 執行 `python -u scripts/publish_player_reel.py --recipe-json "$RECIPE_JSON" --storage gdrive_api --rebuild-catalog --privacy "$PRIVACY" --playlist-title "$PLAYLIST_TITLE" --register-mixed "$MIXED_POLICY" --summary-json /tmp/reel_publish_summary.json ...`。
    6. 若 `dry_run != true` 且 `register_to_list == true`：執行 `python -u scripts/check_privacy_hygiene.py`，僅提交 `config/player_reels.yaml` 與 `web/public/data/highlights_*.json`（含分片檔若有）至 `main`（`git pull --rebase origin main && git push origin main`）。
    7. 透過 `uses: ./.github/workflows/deploy-web.yml` 自動部署 GitHub Pages。
    8. 將 YouTube 連結、播放清單名稱、片長、收錄片段數與已登記球員 UID 清單寫入 `$GITHUB_STEP_SUMMARY`。
- **[NEW]** `notebooks/colab_player_reel_publish.ipynb`（延續 `colab_highlights_merge.ipynb` 6-Cell 規格）
  - **Cell 1（環境自檢與依賴安裝）**：偵測 GPU（T4/L4 自動啟用 `--hwaccel auto`，CPU Runtime 亦可執行），安裝 `ffmpeg`、`fonts-noto-cjk` 與 `requirements-highlights.txt`。
  - **Cell 2（掛載 Google Drive 與同步倉庫）**：`drive.mount("/content/drive")`，clone/reset `chinlinkao/taichung-pirates-analytics-mwg` `main` 至 `/content/workspace`，檢查 `/content/drive/MyDrive/pirates_baseball/highlights` 目錄。
  - **Cell 3（貼上配方 JSON 或選取配方檔）**：提供 `RECIPE_JSON` 輸入欄；若留空則自動讀取 `MyDrive/pirates_baseball/recipes/` 最新一份 `reel_recipe_*.json` 或彈出 Colab 檔案上傳框。提供可調參數：`PRIVACY_STATUS = "unlisted"`、`PLAYLIST_TITLE = "Pirates Player Reels"`、`REGISTER_TO_LIST = True`、`REGISTER_MIXED_POLICY = "all_participants"`、`BACKUP_MP4_TO_DRIVE = True`、`AUTO_GIT_PUSH = True`、`DRY_RUN = False`。
  - **Cell 4（載入憑證 Secrets 或 Drive `.env`）**：優先讀取 Colab Secrets（`userdata.get`）之 `GOOGLE_CLIENT_ID`、`GOOGLE_CLIENT_SECRET`、`GOOGLE_REFRESH_TOKEN`、`YOUTUBE_REFRESH_TOKEN`、`YOUTUBE_PLAYER_REELS_PLAYLIST_ID`、`GITHUB_PAT`；缺漏時自動回退讀取 `/content/drive/MyDrive/pirates_baseball/secrets/.env`。
  - **Cell 5（執行剪輯 → 上傳 YT → 加入播放清單 → 登記清單 → 推送部署）**：於高速 SSD `/content/reel_cache` 執行 `scripts/publish_player_reel.py`，同步備份 `.mp4` / `.chapters.txt` / `.report.json` 回 `MyDrive/pirates_baseball/outputs/reels/`，印出可點擊 YouTube 連結與登記摘要；若 `AUTO_GIT_PUSH=True` 且 `GITHUB_PAT` 就緒，自動通過 `check_privacy_hygiene.py` 並推送 `config/player_reels.yaml` 與 `web/public/data/highlights_*.json` 至 `main` 觸發部署。
  - **Cell 6（FUSE 安全寫回與釋放執行階段）**：`os.sync()` ＋ `drive.flush_and_unmount()` ＋ 可選 `runtime.unassign()`。

---

### D. 前端戰情看板（遵循 MWG 1.0 `copy-button`、`html` 與 `AGENTS.md`）
- **[MODIFY]** [highlights-store.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/core/highlights-store.ts)
  - 新增常數與純函式：
    - `CLOUD_REEL_WORKFLOW_URL = "https://github.com/chinlinkao/taichung-pirates-analytics-mwg/actions/workflows/build-player-reel.yml"`
    - `COLAB_REEL_NOTEBOOK_URL = "https://colab.research.google.com/github/chinlinkao/taichung-pirates-analytics-mwg/blob/main/notebooks/colab_player_reel_publish.ipynb"`
    - `serializeCompactRecipe(recipe: ReelRecipeV11): string`（輸出無換行精簡單行 JSON）
  - 擴充 `BuiltRecipeBundle` 新增 `compactJson: string`。
- **[MODIFY]** [reel-cart.ts](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/components/reel-cart.ts)
  - 於 `titleInput` 欄位下方新增簡短隱私提示文字：「若要公開登記至「🏆 年度個人精華」，建議標題使用遮罩名（如 `高〇展`）；YouTube 預設上傳為不公開並加入 `"Pirates Player Reels"` 播放清單。」
  - 於 `exportBtnRow`（`⬇️ 下載配方檔`、`複製剪片指令` 右側）新增按鈕：
    - **`☁️ 雲端剪輯上傳 YT`**（`type="button"`、`className="btn btn-highlight"`、`aria-expanded="false"`、`aria-controls="reel-cloud-panel"`；空車時 `disabled`）。
  - 點擊時展開／收合內嵌雲端執行面板 `#reel-cloud-panel`（遵循 MWG `html` 指南：在既有 `<dialog>` 內採用內嵌展開區塊而非巢狀 modal，使用 `role="region"` ＋ `aria-labelledby`）：
    - 展開時即時產生 `bundle = store.buildRecipe(readRecipeOptions())`，更新 `#reel-cloud-recipe-json`（`<pre role="region" aria-label="雲端剪輯配方 JSON" tabindex="0"><code id="reel-cloud-recipe-json">`）與 CLI 指令預覽，並自動嘗試複製精簡 `recipe_json` 至剪貼簿，於面板專屬 `role="status"` live region 播報結果（沿用 `\u00A0` 避免 VoiceOver 漏報重複訊息）。
    - 內含 MWG `copy-button`（`command="--copy" commandfor="reel-cloud-recipe-json"`）**「📋 複製配方 JSON」**，共用既有 `root` 單一事件委派路徑，絕不重複註冊監聽器。
    - 內含兩張並排雲端啟動卡片（外部連結嚴格採用原生 `<a target="_blank" rel="noopener noreferrer">`）：
      1. **GitHub Actions 雲端全自動（推薦・免設額外密鑰）**：`🚀 前往 GitHub Actions 執行 ↗` ＋ 3 步驟說明（Run workflow → 貼上配方 JSON → 自動剪輯、上傳 YT 並登記至個人精華清單）。
      2. **Google Colab（支援 GPU 加速 / Drive 成片備份）**：`📓 在 Google Colab 開啟 ↗` ＋ 3 步驟說明（開啟 Notebook → Cell 3 貼上配方 JSON → 全部執行完成剪輯、上傳 YT 與登記）。
  - 監聽表單所有欄位（標題、副標題、模式、比例、幀率、4 個核取方塊）之 `input` / `change` 事件，當 `#reel-cloud-panel` 處於展開狀態或剪輯車異動時即時同步 `#reel-cloud-recipe-json`，杜絕複製到過期設定。
- **[MODIFY]** [components.css](file:///c:/Users/chinl/OneDrive/文件/就是棒MWG/web/src/styles/components.css)
  - 新增 `.btn-highlight`（沿用既有光暗雙模高對比靛紫 token `--color-highlight-accent` / `--color-highlight-soft` / `--color-highlight-border`）、`.reel-cloud-panel`、`.reel-cloud-cards`、`.reel-cloud-card`、`.reel-cloud-json-pre` 與 `.reel-privacy-hint` 樣式（支援深淺雙模、行動裝置單欄自適應與 `min-block-size >= 24px` 觸控友善尺寸）。

---

## 五、風險與防呆清單

| 風險項目 | 防護機制 |
| :--- | :--- |
| **YouTube API 每日配額上限（10,000 units）** | 單支 `videos.insert` 耗 1,600 units；`upload_video_to_youtube()` 已內建 `QuotaExceededError` 捕捉與指數退避重試，播放清單建立/加入失敗僅記 `[WARN]` 不影響已上傳影片紀錄與清單登記。 |
| **未審核專案 `unlisted` 被強制鎖為 `private`** | 沿用 `src/highlights_sync.py` 實測檢查機制，偵測到降級時印出明確警示提醒（不中斷登記流程），可於 YouTube Studio 手動切回不公開或申請專案審核。 |
| **Git 併發推送衝突** | `build-player-reel.yml` 與 `update-data.yml` / `sync-highlights.yml` 共用 `concurrency: group: "data-pipeline", cancel-in-progress: false`，推送前執行 `git pull --rebase origin main`。 |
| **未成年真實姓名外洩風險** | 公開 `config/player_reels.yaml` 寫入前強制經 `sanitize_public_reel_title()` 淨化，且 CI 與 Colab 提交前皆強制執行 `scripts/check_privacy_hygiene.py`（紅燈即阻擋提交）。 |
| **Google Drive FUSE 隨機讀寫卡頓** | Colab 一律將快取、轉碼暫存與輸出置於本機高速 SSD `/content/reel_cache`，完成後再單次複製回 Drive 並於結束時呼叫 `drive.flush_and_unmount()`。 |
| **前端純靜態零密鑰暴露與中文輸入安全** | 前端僅唯讀載入靜態 JSON 與組裝 `recipe_json`，零後端寫入、零嵌入任何 token；`createReelCart` 不影響既有 IME 組字處理，並於表單變更時即時同步雲端配方 JSON。 |

---

## 六、分階段驗證與上線驗收計畫

### 1. Python 離線單元與閉環測試（新增 `tests/test_player_reel_publish.py`）
- 測試 `tools/player_reel/registry.py`：單人登記、跨球員合輯 `all_participants` 登記、`none` 策略、`yt_id` 冪等去重與置頂排序、真實姓名自動替換遮罩名、排除 `coach_pitch_888`。
- 測試 `src/highlights_sync.py`：`ensure_youtube_playlist()` 命中既有 `"Pirates Player Reels"`（含多頁翻頁）、不存在時自動建立 `unlisted`、API 失敗降級回傳 `None` 不拋錯。
- 測試 `tools/player_reel/storage.py`：`GDriveAPIBackend` 型態 B 根目錄回退與 `uploaded/` 主影片回退。
- 測試 `scripts/publish_player_reel.py`（全 Mock 閉環）：驗證 `--recipe-json` / `--recipe-b64` / `--recipe` 解析、章節自動嵌入 YouTube 說明欄、上傳與加入 `"Pirates Player Reels"` 播放清單、寫入 `config/player_reels.yaml`、重建 `highlights_index.json` 後 `players[uid].reels` 出現新成片，以及通過 `check_privacy_hygiene.py`。
- 執行指令：
  ```powershell
  .venv\Scripts\python.exe -m pytest tests/test_player_reel_publish.py tests/test_highlights_sync.py -v
  ```

### 2. 後端強制驗證閘道（`AGENTS.md`）
```powershell
.venv\Scripts\python.exe scripts/build_highlights_index.py --offline-public-only
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
```

### 3. 前端單元測試與強制驗證閘道（`AGENTS.md`）
- 於 `web/src/tests/highlights.test.ts` 新增測試：
  - `serializeCompactRecipe()`、`BuiltRecipeBundle.compactJson`、`CLOUD_REEL_WORKFLOW_URL`、`COLAB_REEL_NOTEBOOK_URL`。
  - `createReelCart` 渲染「`☁️ 雲端剪輯上傳 YT`」按鈕、空車 `disabled`、展開／收合 `#reel-cloud-panel`、表單即時同步 JSON 與隱私提示文案。
- 依序執行並確認全數通過：
  ```powershell
  Set-Location web; npm run typecheck; npm test; npm run build
  npx.cmd modern-web-guidance@latest legacy-scan ./web/src
  ```

### 4. 實機 Dry-Run 與實戰短精華驗收
1. **本機前端 UI 檢查**：啟動 `npm run dev`，從「精華影音剪輯」挑 3–5 球加入剪輯車 → 開啟剪輯車 → 點擊「`☁️ 雲端剪輯上傳 YT`」→ 確認精簡 JSON 自動複製、修改標題／模式時 JSON 即時更新、雙雲端連結正確、光暗色與手機版面正常。
2. **GitHub Actions 實機驗收**：推送後手動觸發 `build-player-reel.yml`，先勾選 `dry_run: true` 驗證配方解析與 `GDriveAPIBackend` 連線；再取消 `dry_run` 實測產出成片，確認影片上傳為 `unlisted` 且附章節、已加入 `"Pirates Player Reels"` 播放清單、`config/player_reels.yaml` 完成淨化登記並部署 GitHub Pages，網站對應球員頁「🏆 年度個人精華」卡片正確顯示。
3. **Google Colab 實機驗收**：開啟 `notebooks/colab_player_reel_publish.ipynb`，掛載 Drive、貼上精簡 `recipe_json` 執行全流程，確認 T4 GPU 加速正常、成片備份至 `MyDrive/pirates_baseball/outputs/reels/`、上傳至 `"Pirates Player Reels"` 並完成登記同步。
