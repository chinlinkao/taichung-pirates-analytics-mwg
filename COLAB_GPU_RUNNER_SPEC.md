# Google Colab GPU 雲端加速三軌辨識管線規格書 (Colab GPU Runner Spec)

> **給 Agent 的執行指引（Agent Instructions）**
> 1. 實作前請先閱讀 `PLAYER_CLIPS_IDENTIFICATION.md`，以及 `src/clips_pipeline.py`、`src/clips_scorebug.py`、`src/clips_asr.py`、`src/clips_vlm_fallback.py`。
> 2. 本次修改必須確保**「雙環境無縫相容」**：在 Google Colab (CUDA GPU) 上自動啟用高規模型與硬體加速；在本機無 GPU 環境或執行 `pytest` 離線單元測試時，100% 保持原有行為與測試通過。
> 3. 完成後請執行 `pytest tests/` 確認所有既有單元測試皆綠燈通過。

---

## 一、任務總覽

| 編號 | 目標檔案 | 修改內容摘要 |
| :--- | :--- | :--- |
| **Part 1** | `src/clips_asr.py` | 自動偵測 CUDA GPU：在 GPU 環境自動升級為 `large-v3-turbo` (`float16` + `vad_filter=True`)；在 CPU 環境維持 `base` (`int8`)。支援環境變數覆寫。 |
| **Part 2** | `src/clips_scorebug.py` | 1. 支援 RapidOCR 啟用 `CUDAExecutionProvider`（若環境具備 `onnxruntime-gpu`），失敗時優雅降級回 CPU。<br/>2. 影片讀取優先檢查 `CLIPS_VIDEO_CACHE_DIR`（Google Drive 同步目錄），若已存在 MP4 則直接讀取不呼叫 `yt-dlp`；若需呼叫 `yt-dlp`，支援讀取 `YT_COOKIES_PATH`。 |
| **Part 3** | `notebooks/colab_pipeline_runner.ipynb` | 建立一鍵執行的 Colab Notebook：檢查 T4/L4 GPU ➔ 掛載 Google Drive 並軟連結 `data/` ➔ 安裝依賴 ➔ 從 Colab Secrets 載入 Tier 1 `GEMINI_API_KEY` ➔ 執行三軌管線 ➔ 自動呼叫 `runtime.unassign()` 釋放運算單元。 |

---

## 二、詳細實作規格

### Part 1：`src/clips_asr.py` — Whisper 模型與 CUDA 硬體自適應升級

1. **新增硬體與模型自動選擇函式 `_resolve_whisper_config()`**：
   - 檢測是否具備可用的 CUDA 裝置（可透過 `ctranslate2.get_cuda_device_count() > 0` 或 `torch.cuda.is_available()` 判斷，需包含 `try/except` 防止未安裝套件時報錯）。
   - **當偵測到 CUDA GPU 時（如 Colab T4 / L4）**：
     - 預設模型：`os.getenv("WHISPER_MODEL", "large-v3-turbo")`
     - 裝置與精度：`device = os.getenv("WHISPER_DEVICE", "cuda")`, `compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "float16")`
   - **當僅有 CPU 時（如本機筆電或 CI 測試）**：
     - 預設模型：`os.getenv("WHISPER_MODEL", "base")`
     - 裝置與精度：`device = os.getenv("WHISPER_DEVICE", "cpu")`, `compute_type = os.getenv("WHISPER_COMPUTE_TYPE", "int8")`
2. **啟用 VAD 靜音過濾與進度輸出**：
   - 在呼叫 `model.transcribe(...)` 時，預設啟用 `vad_filter=True`（可搭配 `vad_parameters=dict(min_silence_duration_ms=500)`），從源頭抑制靜音段重複 `initial_prompt` 的幻覺，並加快長影片轉錄速度。
   - 初始化 `WhisperModel` 時印出清楚的 Log，例如：`[ASR] Initializing faster-whisper (model=large-v3-turbo, device=cuda, compute_type=float16)`。

---

### Part 2：`src/clips_scorebug.py` — RapidOCR GPU 加速與 Google Drive 影片防擋機制

1. **RapidOCR GPU 加速（含安全降級 Fallback）**：
   - 在初始化 `RapidOCR` 實例時，檢查 `onnxruntime.get_available_providers()` 是否包含 `"CUDAExecutionProvider"`（且環境變數 `SCOREBUG_FORCE_CPU != "1"`）。
   - 若支援 CUDA，嘗試以 GPU Provider 初始化（如 `RapidOCR(det_use_cuda=True, cls_use_cuda=True, rec_use_cuda=True)`，請依專案目前安裝的 `rapidocr_onnxruntime` 支援參數實作，並用 `try/except Exception` 包覆：一旦初始化或單幀推理拋出 CUDA/cuDNN 例外，自動 fallback 回預設 CPU `RapidOCR()`，確保絕不崩潰）。
2. **繞過 YouTube 機房 IP 封鎖（本機/Drive 預載影片優先 + Cookies 備援）**：
   - 在下載或取得 YouTube 影片檔的函式中：
     - **Step A（優先讀取預載檔案）**：支援環境變數 `CLIPS_VIDEO_CACHE_DIR`（預設查找 `data/videos/` 或現有影片快取目錄）。若 `{video_id}.mp4`（或 `.mkv` / `.webm`）已存在且檔案大小 `> 1MB`，直接回傳該路徑，**完全跳過 `yt-dlp` 網路請求**。
     - **Step B（`yt-dlp` Cookies 支援）**：若檔案不存在需呼叫 `yt-dlp` 下載，檢查環境變數 `YT_COOKIES_PATH`（例如指向 Google Drive 中的 `cookies.txt`）。若該檔案存在，自動在 `yt-dlp` 指令參數中加入 `--cookies <YT_COOKIES_PATH>`。

---

### Part 3：建立 `notebooks/colab_pipeline_runner.ipynb`

請建立一個符合 Jupyter Notebook (`.ipynb` v4 JSON 格式) 的檔案 `notebooks/colab_pipeline_runner.ipynb`，包含以下 **6 個結構清晰的執行區塊（Cells）** 與繁體中文 Markdown 說明：

#### Cell 1：確認 GPU 配置（推薦使用 T4 或 L4 GPU）
- 執行 `!nvidia-smi` 與 Python 檢查，印出目前分配到的 GPU 型號。若未分配到 GPU，印出警告提示使用者至「執行階段 > 變更執行階段類型」切換為 **T4 GPU**（每小時僅約 1.9 運算單元）或 **L4 GPU**。

#### Cell 2：掛載 Google Drive (5TB) 並雙向軟連結 `data/` 目錄
- 掛載 `/content/drive`。
- 提供清楚的變數設定：
  - `DRIVE_PROJECT_DIR = "/content/drive/MyDrive/pirates_baseball"`（存放持久化 `data/` 與預下載影片的 Google Drive 路徑）
  - `REPO_URL` 或直接從 Google Drive 同步專案程式碼至 `/content/workspace`。
- **關鍵持久化機制**：
  - 確保 `DRIVE_PROJECT_DIR/data` 下具備 `scorebug_cache`、`transcripts`、`vlm_cache`、`videos` 等子資料夾。
  - 將 Colab 工作目錄下的 `./data` 以軟連結（Symlink）指向 `DRIVE_PROJECT_DIR/data`，確保每一場跑完的 OCR 快取、Whisper 逐字稿、VLM 快取與 SQLite 資料庫**即時寫入 Google Drive**，絕不因斷線遺失。

#### Cell 3：安裝三軌管線與 GPU 加速套件
- 安裝必要套件（加上 `-q` 保持輸出乾淨）：
  - `faster-whisper`、`rapidocr-onnxruntime`、`onnxruntime-gpu`、`google-genai`、`pypinyin`、`opencv-python-headless`、`yt-dlp`、`python-dotenv` 等專案相依套件。

#### Cell 4：載入 Colab Secrets (`GEMINI_API_KEY`) 與設定最佳環境變數
- 透過 `from google.colab import userdata` 自動讀取 `userdata.get('GEMINI_API_KEY')` 並寫入 `os.environ["GEMINI_API_KEY"]`。
- 設定環境變數：
  - `os.environ["WHISPER_MODEL"] = "large-v3-turbo"`
  - `os.environ["WHISPER_DEVICE"] = "cuda"`
  - `os.environ["WHISPER_COMPUTE_TYPE"] = "float16"`
  - `os.environ["GEMINI_VLM_MODEL"] = "gemini-3.8-flash"`
  - `os.environ["GEMINI_STRONG_VLM_MODEL"] = "gemini-4-hydrogen"`
  - `os.environ["CLIPS_VIDEO_CACHE_DIR"] = f"{DRIVE_PROJECT_DIR}/data/videos"`
- 附帶一段 5 行的 Tier 1 连通性快速自檢（確認 `GEMINI_API_KEY` 有效）。

#### Cell 5：執行三軌辨識管線與匯出前端 JSON
- 提供可調參數（如指定特定 `event_id` / `video_id`、或設定 `RESET_VLM = False`）。
- 呼叫 `src/clips_pipeline.py` 主流程與 `src/export_clips_json.py`，並將匯出的 `player-clips.json` 同步備份一份至 `DRIVE_PROJECT_DIR/data/player-clips.json`。

#### Cell 6：執行完畢自動關機（退還 GPU，保護 200 個運算單元）
- 提供開關變數 `AUTO_SHUTDOWN_GPU = True`。
- 在 `try...finally` 或確認檔案皆已 `os.sync()` 寫入 Google Drive 後，若 `AUTO_SHUTDOWN_GPU` 為 `True`，執行：
  ```python
  import os
  from google.colab import runtime
  os.sync()
  print("✅ 所有快取與資料庫已同步寫入 Google Drive！正在自動釋放 Colab GPU 運算單元...")
  runtime.unassign()
  ```

---

## 三、驗收標準（Acceptance Criteria）

1. **向後相容與測試通過**：在本機執行 `pytest tests/`，所有既有測試案例（含 `test_asr_half_anchor.py`, `test_clips_p1.py`, `test_vlm_fallback.py`, `test_youtube_match.py`）必須 100% 通過。
2. **Notebook 格式合法**：`notebooks/colab_pipeline_runner.ipynb` 為合法 JSON 格式（可用 `python -m json.tool notebooks/colab_pipeline_runner.ipynb > /dev/null` 驗證無語法錯誤）。
3. **無 GPU 安全退回**：在沒有安裝 `onnxruntime-gpu` 或沒有 NVIDIA GPU 的電腦上呼叫 `clips_scorebug.py` 與 `clips_asr.py`，不會拋出任何 `ImportError` 或 CUDA 例外，並自動退回 CPU + `base` 模型。