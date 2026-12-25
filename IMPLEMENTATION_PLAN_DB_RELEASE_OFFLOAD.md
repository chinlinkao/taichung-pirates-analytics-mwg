# 台中小海盜棒球數據庫 — ADR-01：SQLite 資料庫與大型衍生資產卸載至 GitHub Releases 實作計畫

> **文件編號**：ADR-01 / `IMPLEMENTATION_PLAN_DB_RELEASE_OFFLOAD.md`  
> **建立日期**：2026-12-25  
> **適用對象**：AGY（AI Coding Agent）與專案維護者  
> **關聯文件**：[ARCHITECTURE.md](ARCHITECTURE.md)、[PROJECT_FILES.md](PROJECT_FILES.md)、[AGENTS.md](AGENTS.md)、[IMPLEMENTATION_PLAN_F01_GIT_BLOAT_REMEDIATION.md](IMPLEMENTATION_PLAN_F01_GIT_BLOAT_REMEDIATION.md)  
> **計畫定位**：將高頻異動之二進位資料庫（`data/pirates.db`）與大型中介側車檔（`data/segment_durations_manifest.json`）從 Git `main` 分支常態追蹤移出，改由 **GitHub Releases Copy-on-Write 快照 ＋ Git 輕量指標檔（`data/pipeline_state.json`）** 管理，徹底斬斷 `.git` 歷史體積雪崩，同時維持零月費、零新增雲端帳號與 100% 向後相容。

---

## 0. AGY 開工前強制核查清單（Pre-Flight Discovery）

> **嚴禁盲目修改**：AGY 開始編寫程式碼前，必須先於本機唯讀執行以下 5 項查核，並將實測結果寫入實作紀錄；若發現與本計畫假設衝突，須先調整對應步驟。

1. **量測目前 Git 體積與目標檔追蹤狀態**：
   ```powershell
   git count-objects -vH
   git ls-files -s data/pirates.db data/segment_durations_manifest.json
   ```
2. **確認儲存庫可見性（Public vs Private）**：
   - 確認 GitHub Repo `chinlinkao/taichung-pirates-analytics-mwg` 為 Public 或 Private（將決定無 Token 唯讀下載路徑與 API Rate Limit 策略）。
3. **盤點所有直接引用目標檔案的路徑**：
   ```powershell
   git grep -n "pirates\.db"
   git grep -n "segment_durations_manifest\.json"
   ```
   - 核對結果是否全數涵蓋於本計畫第 4.4 節異動清單中；若有額外腳本或測試直接假設該二檔已存在於 fresh clone 中，須補入改造範圍。
4. **確認既有工作流程與自動化測試契約**：
   - 詳讀 `.github/workflows/{update-data,sync-highlights,build-player-reel,deploy-web}.yml` 的 `permissions` 欄位（確認是否已有 `contents: write`）與 `tests/test_phase3_automation.py` 對 YAML 內容的斷言。
5. **確認 GitHub Releases 現行權限與分支保護**：
   - 確認 `main` 是否設有 Branch Protection；確認 `GITHUB_TOKEN` 在 Actions 內具備建立／更新 Releases 的權限。

### 0.1 2026-12-25 實測核查紀錄

- **儲存庫體積與追蹤狀態**：本機 `.git` 共 **82.62 MiB**（loose `47.43 MiB` / 618 物件 ＋ pack `35.19 MiB` / 5,167 物件）；遠端體積 **55,557 KB（~54.3 MiB）**。目標檔案均在 Git 追蹤中：`data/pirates.db`（188 版，pack 實佔 **48.91 MB**，現 5.28 MB）與 `data/segment_durations_manifest.json`（5 版、0 delta，pack 實佔 **0.84 MB**，現 2.36 MB）。
- **儲存庫可見性**：`chinlinkao/taichung-pirates-analytics-mwg` 已實測確認為 **PUBLIC**（本機／Colab 執行唯讀 `pull` 可零 Token 直接下載；僅 `push` 需憑證）。
- **工作流程權限與鎖**：`update-data.yml`、`sync-highlights.yml`、`build-player-reel.yml` 皆已設定 `permissions: contents: write` 與 `concurrency: group: "data-pipeline"`（`cancel-in-progress: false`）。
- **引用盤點補充**：除原列核心腳本外，額外盤點到 `web/src/tests/local-clips-plugin.test.ts`、`scripts/sync_colab_outputs.py`、`tests/test_sync_colab_outputs.py`、`tools/player_reel/roster.py`、`scripts/export_match_links.py`、`scripts/download_match_audios.py`、`scripts/download_match_videos.py` 需同步納入第 4.4 節。
- **配套治理計畫**：幽靈提交止血、JSON 冷熱分片與 CI 體積閘道詳見 [IMPLEMENTATION_PLAN_F01_GIT_BLOAT_REMEDIATION.md](IMPLEMENTATION_PLAN_F01_GIT_BLOAT_REMEDIATION.md)。

---

## 1. 需求對齊、範圍邊界與預設假設

### 1.1 功能性需求（Functional Requirements）
1. **狀態快照同步工具（`scripts/state_store.py`）**：提供純標準庫 Python CLI 與可匯入函式，支援 `pull`、`push`、`verify`、`backup-monthly`、`prune`、`rollback`、`status` 七項操作。
2. **確定性完整性保證**：上傳 SQLite 前必須透過官方 `sqlite3.Connection.backup()` 產生一致性快照（杜絕 WAL 未落盤損毀），並通過 `PRAGMA integrity_check` 與 `PRAGMA foreign_key_check`。
3. **零空窗發布（Copy-on-Write）**：發布新快照至 Rolling Release `data-latest` 時，採用**版本化不可變檔名**上傳並驗收後，才更新納入 Git 版控的輕量指標檔 `data/pipeline_state.json`，最後再清理過期舊資產，絕不出現「先刪後傳」的空窗期。
4. **內容去重與按需跳過**：
   - 拉取時若本機檔案 SHA-256 已等於 `data/pipeline_state.json` 記錄值，**跳過下載**（毫秒級完成）。
   - 推送時若邏輯內容未實質變更（或本機未修改檔案），**跳過無意義上傳與提交**。
5. **自動月度冷備份**：每月首次成功推送時，自動建立不可變封存 Release（Tag：`data-backup-YYYY-MM`），確保任何誤操作皆可跨月還原。
6. **無縫整合既有管線**：完整串接 GitHub Actions（3 支資料流程）、本機 `.bat` / `run_pipeline.py`、Modal（`modal_clips_scheduler.py`）、Colab（`cloud_clips_update.py` 與相關 Notebooks）與隱私稽核（`check_privacy_hygiene.py`）。

### 1.2 非功能性需求與約束（Non-Functional Requirements）
- **預算上限**：嚴格維持 **NT$ 0 / 月**，不新增第三方雲端服務或付費帳號。
- **依賴最小化**：`scripts/state_store.py` **嚴禁引入第三方套件**（僅使用 Python 3.11+ 標準庫：`sqlite3`, `gzip`, `hashlib`, `json`, `urllib`, `pathlib`, `tempfile`, `os`, `time`, `argparse`），確保於最小環境（如 Modal CPU 守門、CI `pip install` 之前、乾淨本機）皆可直接執行。
- **效能目標**：`pirates.db`（5.26 MB）與 `segment_durations_manifest.json`（2.23 MB）經 `gzip` 壓縮後合計預估 ~2.0–2.8 MB，CI `pull` 耗時應 **< 5 秒**，本機命中快取時 **< 0.3 秒**。
- **語言與規範**：嚴格遵守 `AGENTS.md`——繁體中文註解與訊息、SQLite `PRAGMA foreign_keys = ON`、不破壞既有棒球數據不變量。

### 1.3 範圍邊界（In-Scope vs Out-of-Scope）
- **In-Scope（本次實作）**：
  - 卸載 `data/pirates.db`（5.26 MB）與 `data/segment_durations_manifest.json`（2.23 MB）至 GitHub Releases。
  - 新增納入 Git 版控之權威指標檔 `data/pipeline_state.json`（< 5 KB 純文字）。
  - 所有讀寫上述兩檔之 CI Workflows、Python 腳本、Windows `.bat`、Colab Notebooks 與單元測試。
- **Out-of-Scope（明確排除，避免過度發散）**：
  - `web/public/data/*.json` 與 `web/public/gameday/*.html`（仍留於 Git 供 `deploy-web.yml` 直接建置；其冷熱分片與確定性輸出由 `IMPLEMENTATION_PLAN_F01_GIT_BLOAT_REMEDIATION.md` 處理）。
  - `deploy-web.yml`（純靜態前端建置流程，本就零依賴 `.db`，本次**不需改動**）。
  - `git filter-repo` 強制改寫既有 Git 歷史（列為 Phase 3 選配獨立 Runbook，絕不與 Phase 1/2 耦合）。

### 1.4 預設假設（Assumptions）
1. 維護人數為 1 人，Repo 為 **Public**（若為 Private 則詳見第 9 節調整項）。
2. `update-data.yml`、`sync-highlights.yml`、`build-player-reel.yml` 共用 `concurrency: group: data-pipeline`（`cancel-in-progress: false`），確保 CI 端對 `data-latest` 的寫入序列化。
3. 本機／Colab／Modal 若需執行「上傳快照（`push`）」，環境中可取得具 `contents: write` 權限之 `GH_TOKEN` 或 `GITHUB_PAT`；僅需「唯讀下載（`pull`）」時，Public Repo 可零憑證運作。

---

## 2. 關鍵實作子決策對比（Sub-ADRs）

AGY 在實作 `scripts/state_store.py` 時，須嚴格遵循以下兩項已裁決的設計（禁止自行簡化回反模式）：

### 子決策 A：Rolling Release 內的資產命名與更新策略

| 評估維度 | 方案 1：覆寫同名檔（先刪 `pirates.db.gz` 再上傳） | 方案 2（採用）：Copy-on-Write 版本化資產檔名 ＋ Git 指標檔 | 方案 3：每次更新建立一個全新 GitHub Release Tag |
| :--- | :--- | :--- | :--- |
| **開發成本** | 低 | 低（多 ~40 行檔名解析與舊版清理邏輯） | 低 |
| **維運複雜度** | 中（半途失敗需人工補救） | **低**（單一 `data-latest` 乾淨可控，自動保留近 5 版） | 高（每年產生 500–1,000 個垃圾 Tag 污染 Git） |
| **故障安全性** | **差**（刪除後上傳中斷會導致全線缺檔） | **極高**（舊版資產在新指標提交前始終存在，零空窗） | 高 |
| **可重現與回滾** | 無法對應歷史 commit 當時的 DB | 每個歷史 commit 的 `pipeline_state.json` 皆指向精準資產，且近 5 版可秒級熱回滾 | 高但 Tag 列表不可讀 |
| **主要取捨** | 存在毀滅性空窗風險，**禁用** | 每次 `push` 需多一次刪除超額舊資產之 API 呼叫 | 汙染 Git Refs，拖慢 `git fetch` |

- **採用方案 2 之量化升級門檻**：當單一 `data-latest` Release 內資產因特殊需求須保留超過 **30 個歷史版本** 或單日更新頻率突破 **50 次/日** 時，改以 Cloudflare R2 物件版本控制取代。

### 子決策 B：資產打包粒度

| 評估維度 | 方案 1：合併為單一 `state-bundle.tar.gz` | 方案 2（採用）：獨立 Gzip 資產（`pirates-*.db.gz` 與 `segment_durations-*.json.gz`） |
| :--- | :--- | :--- |
| **開發成本** | 低 | 低 |
| **網路與儲存效率** | 差（只改 DB 也要連同側車檔一起重傳與重下） | **優**（`update-data.yml` 通常只動 DB、不動側車檔，可單獨更新異動資產，按需 `--assets db` 拉取） |
| **跨腳本相依性** | 高（Modal CPU 守門被迫下載不需要的側車檔） | **低**（各腳本只拉取實際需要的資產鍵名） |
| **主要取捨** | 減少 1 次 HTTP 請求，但喪失粒度控制 | 最多 2 次 HTTP 請求（合計 < 2.5 MB，差異可忽略） |

---

## 3. 目標架構藍圖與核心資料流

### 3.1 系統脈絡與儲存分層圖

```mermaid
flowchart TB
    subgraph GitMain["Git main 分支 (純文字與輕量資產)"]
        PTR["data/pipeline_state.json (< 5 KB)\n權威版本指標 (revision / asset_name / sha256)"]
        SRC["程式碼 / config / 去敏 Manifest / web 靜態 JSON"]
    end

    subgraph GHRel["GitHub Releases (大型二進位與衍生快照)"]
        LATEST["Rolling Tag: data-latest\n保留近 5 版不可變資產:\n• pirates-r{rev}-{sha8}.db.gz\n• segment_durations-r{rev}-{sha8}.json.gz"]
        MONTHLY["Immutable Tags: data-backup-YYYY-MM\n每月自動建立冷備份快照"]
    end

    subgraph Consumers["讀寫消費端 (共用 scripts/state_store.py)"]
        CI["GitHub Actions (鎖: data-pipeline)\n• update-data.yml\n• sync-highlights.yml\n• build-player-reel.yml"]
        CLOUD["雲端 GPU Worker\n• Modal (CPU 守門 / L4 GPU)\n• Colab Notebooks"]
        LOCAL["本機開發環境\n• run_pipeline.py / *.bat\n• vite-plugin-local-clips.ts"]
    end

    PTR -->|"1. 讀取期望 asset_name + sha256"| Consumers
    LATEST -->|"2. 快取未命中時下載並驗算 sha256"| Consumers
    CI -->|"3a. Copy-on-Write 上傳新版本資產"| LATEST
    CI -->|"3b. 每月首次同步寫入冷備份"| MONTHLY
    CI -->|"4. 驗收通過後原子更新指標並 commit"| PTR
    CLOUD -->|"讀取 DB / 寫回快照"| LATEST
    LOCAL -->|"pull / push"| LATEST
```

### 3.2 `push` 零空窗發布與樂觀併發控制時序圖

```mermaid
sequenceDiagram
    autonumber
    participant Caller as 呼叫端 (CI / 本機 / Colab)
    participant Store as scripts/state_store.py
    participant DB as 本機 data/pirates.db
    participant Rel as GitHub Releases API (data-latest)
    participant Ptr as data/pipeline_state.json

    Caller->>Store: state_store.py push --assets db,durations --source update-data
    Store->>DB: sqlite3.backup() 至暫存檔 + integrity_check + foreign_key_check
    Store->>Store: 計算未壓縮 raw_sha256 與內容指紋 (content_fingerprint)
    Store->>Ptr: 比對既有指標內之 content_fingerprint
    alt 所有目標資產皆無實質異動 (且未帶 --force)
        Store-->>Caller: 跳過上傳，輸出 skipped_no_change (Exit 0)
    else 存在實質異動
        Store->>Store: gzip 壓縮 (mtime=0 確定性壓縮)，產出 {key}-r{rev}-{sha8}.{ext}.gz
        Store->>Rel: GET /releases/tags/data-latest (不存在則自動建立)
        Store->>Rel: 樂觀檢查：確認遠端最新 revision 不高於本機基準 (除非 --force)
        Store->>Rel: POST 上傳新版本化資產 (附指數退避重試)
        Store->>Rel: 驗證上傳回傳之 asset_id、size 與下載 URL
        Store->>Ptr: 原子寫入更新 data/pipeline_state.json (新 asset_name / sha256 / revision++)
        opt 本月尚無 data-backup-YYYY-MM Tag
            Store->>Rel: 建立不可變月度備份 Release 並上傳本次資產
        end
        Store->>Rel: 清理 data-latest 中每個 key 超過保留數 (keep=5) 之最舊資產
        Store-->>Caller: 輸出結構化 JSON 摘要 (Exit 0)
        Note over Caller: 呼叫端隨後將 data/pipeline_state.json 與其他靜態異動一同 commit & push main
    end
```

---

## 4. 介面契約、資料模型與模組規格

### 4.1 權威指標檔 Schema（`data/pipeline_state.json`，納入 Git 版控）

```json
{
  "schema_version": "1.0",
  "repository": "chinlinkao/taichung-pirates-analytics-mwg",
  "release_tag": "data-latest",
  "revision": 1,
  "updated_at": "2026-12-25T09:45:00+08:00",
  "updated_by": "github-actions:update-data",
  "assets": {
    "db": {
      "local_path": "data/pirates.db",
      "asset_name": "pirates-r000001-a1b2c3d4.db.gz",
      "codec": "gzip",
      "raw_sha256": "a1b2c3d4...",
      "raw_bytes": 5515264,
      "gzip_sha256": "e5f60718...",
      "gzip_bytes": 1824512,
      "content_fingerprint": "9f8e7d6c...",
      "sqlite_meta": {
        "schema_tables": 16,
        "matches_count": 191,
        "players_count": 268,
        "clips_count": 4820
      },
      "updated_at": "2026-12-25T09:45:00+08:00"
    },
    "durations": {
      "local_path": "data/segment_durations_manifest.json",
      "asset_name": "segment_durations-r000001-7c6b5a49.json.gz",
      "codec": "gzip",
      "raw_sha256": "7c6b5a49...",
      "raw_bytes": 2338304,
      "gzip_sha256": "11223344...",
      "gzip_bytes": 312840,
      "content_fingerprint": "7c6b5a49...",
      "updated_at": "2026-12-25T09:45:00+08:00"
    }
  },
  "last_monthly_backup_tag": "data-backup-2026-12"
}
```

#### 關鍵契約欄位說明
- **`content_fingerprint`（SQLite 內容指紋，防止無意義重傳的關鍵機制）**：
  - SQLite 檔即使重跑 `parse.py` 寫入完全相同的列，也可能因頁配置或 header counter 不同導致 `raw_sha256` 改變。
  - 計算 `db` 的 `content_fingerprint` 時，以唯讀 SQLite 連線透過確定性 SQL dump（如 `iterdump()` 雜湊，5.26 MB DB 耗時 < 0.4 秒）或依表名字母序遍歷所有使用者表計算 SHA-256。
  - **實作判定**：若 `content_fingerprint` 與既有 `pipeline_state.json` 完全一致，即使檔案 mtime 或 SQLite 內部空頁改變，也判定為「無實質異動」跳過上傳，避免無效 Release 噪音。
- **`raw_sha256` 與 `gzip_sha256`**：
  - `pull` 時先比對本機既有檔的 `raw_sha256`，命中則直接跳過下載；下載完成後依序驗證 `gzip_sha256`（確認傳輸無損）與解壓後的 `raw_sha256`（確認解壓一致）。
- **路徑安全約束**：`local_path` 一律為相對於專案根目錄的 POSIX 相對路徑，且驗證禁止 `..` 或絕對路徑（防 Path Traversal）。

### 4.2 核心模組設計（`scripts/state_store.py`）

#### 模組職責與公開 Python API 簽名
```python
from pathlib import Path
from typing import Literal, Sequence

AssetKey = Literal["db", "durations"]

DEFAULT_REPO = "chinlinkao/taichung-pirates-analytics-mwg"
DEFAULT_RELEASE_TAG = "data-latest"
STATE_POINTER_PATH = Path("data/pipeline_state.json")
KEEP_VERSIONS_PER_ASSET = 5


def create_verified_sqlite_snapshot(src_db: Path, dst_db: Path) -> dict[str, int]:
    """
    使用 sqlite3.Connection.backup() 建立一致性快照（自動收斂 WAL），
    強制開啟 PRAGMA foreign_keys = ON，執行 PRAGMA integrity_check 與
    PRAGMA foreign_key_check；失敗則拋出 StateIntegrityError。
    回傳 sqlite_meta（schema_tables / matches_count / players_count / clips_count）。
    """


def compute_sqlite_content_fingerprint(db_path: Path) -> str:
    """透過唯讀連線以確定性順序計算全表內容 SHA-256 指紋，忽略頁碎片與空閒頁差異。"""


def pull_state_assets(
    repo_root: Path,
    assets: Sequence[AssetKey] = ("db", "durations"),
    *,
    force: bool = False,
    verify_sqlite: bool = True,
    token: str | None = None,
    state_path: Path | None = None,
) -> dict:
    """
    依 data/pipeline_state.json 下載指定資產並原子替換至本機目標路徑。
    - 本機已存在且 raw_sha256 相符（且非 force）→ 跳過下載。
    - 下載至系統 `%TEMP%`（避開 OneDrive 同步鎖檔）暫存檔 → 驗算 gzip_sha256 → 解壓至 `.tmp` → 驗算 raw_sha256
      → 若為 db 則移除殘留 -wal/-shm 並跑 quick_check → os.replace() 原子替換（Windows 遇 `PermissionError`/`OSError` 最多重試 5 次，退避 `0.2s–1.6s`）。
    - 若指標檔缺失，拋出明確 StatePointerMissingError。
    """


def push_state_assets(
    repo_root: Path,
    assets: Sequence[AssetKey] = ("db", "durations"),
    *,
    source: str,
    token: str,
    force: bool = False,
    allow_shrink: bool = False,
    keep_versions: int = KEEP_VERSIONS_PER_ASSET,
    enable_monthly_backup: bool = True,
    dry_run: bool = False,
) -> dict:
    """
    Copy-on-Write 推送本機異動資產至 GitHub Release data-latest：
    1. 驗證每個資產（db 必經 create_verified_sqlite_snapshot；durations 必為合法 JSON）。
    2. 檢查驟降保護：若非 allow_shrink 且 matches_count / players_count 減少或 raw_bytes
       驟降 > 20%，拋出 StateIntegrityError 阻斷上傳。
    3. 計算 content_fingerprint，僅上傳有實質異動（或 force=True）之資產。
    4. 樂觀併發檢核：讀取遠端 data-latest 之最新 revision 資產標記，若遠端已有更高
       revision 且未設 force，拋出 StateConflictError（防止覆寫更新版資料）。
    5. 上傳不可變檔名資產 → 原子寫入 data/pipeline_state.json → 選配建立月度封存
       → 清理超出 keep_versions 之舊資產（永遠保護目前指標指向版本）。
    """


def rollback_state_asset(
    repo_root: Path,
    asset: AssetKey,
    *,
    target_asset_name: str | None = None,
    from_tag: str = DEFAULT_RELEASE_TAG,
    token: str | None = None,
) -> dict:
    """
    將本機與 data/pipeline_state.json 回滾至指定歷史資產（預設取前一版），
    並重新執行 pull 與完整性驗證。
    """
```

#### CLI 介面與標準退出碼（Exit Codes）
```powershell
# 拉取全部（或僅拉取 db）
.venv\Scripts\python.exe scripts/state_store.py pull --assets db,durations
.venv\Scripts\python.exe scripts/state_store.py pull --assets db --force

# 推送異動快照（CI 端使用 GITHUB_TOKEN；本機/Colab 端使用 GH_TOKEN / GITHUB_PAT）
.venv\Scripts\python.exe scripts/state_store.py push --assets db,durations --source github-actions:update-data
.venv\Scripts\python.exe scripts/state_store.py push --assets db --source local:update_all --dry-run

# 檢查本機與指標檔一致性（CI / 本機健康檢核用）
.venv\Scripts\python.exe scripts/state_store.py verify --assets db,durations

# 檢視目前快照狀態與遠端保留版本清單
.venv\Scripts\python.exe scripts/state_store.py status

# 手動觸發月度封存或清理過期舊資產
.venv\Scripts\python.exe scripts/state_store.py backup-monthly --tag data-backup-2026-12
.venv\Scripts\python.exe scripts/state_store.py prune --keep 5

# 緊急回滾至前一版或月度封存點
.venv\Scripts\python.exe scripts/state_store.py rollback --asset db --from-tag data-backup-2026-11
```

| Exit Code | 意義 | 呼叫端處理建議 |
| :---: | :--- | :--- |
| `0` | 成功（含「快取命中跳過」或「無實質異動跳過」） | 繼續下一步 |
| `2` | 參數錯誤或 `data/pipeline_state.json` 缺失／格式毀損 | 立即中止並修復指標檔 |
| `3` | 完整性驗證失敗（SHA-256 不符 / SQLite `integrity_check` 失敗 / 驟降保護觸發） | 立即中止，絕不覆寫本機或遠端 |
| `4` | 憑證缺失或權限不足（HTTP 401/403） | 立即中止並提示設定 `GH_TOKEN` / `contents: write` |
| `5` | 樂觀併發衝突（遠端 `data-latest` 存在更新 revision） | 立即中止，提示先 `git pull` 與 `state_store.py pull` |
| `6` | 外部網路／GitHub API 重試耗盡（5xx / Timeout / 429） | 中止該次排程，待下次重試或觸發告警 |

### 4.3 GitHub API 實作契約（零第三方依賴 ＋ Public/Private 雙容錯）
- **Token 解析順序**：`--token` > `os.environ["GITHUB_TOKEN"]` > `os.environ["GH_TOKEN"]` > `os.environ["GITHUB_PAT"]`。
- **Repo 識別順序**：`--repo` > `os.environ["GITHUB_REPOSITORY"]` > `data/pipeline_state.json["repository"]` > `DEFAULT_REPO`。
- **下載路徑策略（相容 Public 與 Private Repo）**：
  - 若**未提供 Token（Public Repo 本機免認證快速下載）**：直接下載 `https://github.com/{repo}/releases/download/{tag}/{asset_name}`（`urllib.request` 自動跟隨 302 轉址至 GitHub CDN）。
  - 若**有提供 Token（CI 內建或 Private Repo）**：透過 `GET https://api.github.com/repos/{repo}/releases/tags/{tag}` 取得 `asset_id`，再以 `Accept: application/octet-stream` ＋ `Authorization: Bearer {token}` 下載。**必須自訂 `HTTPRedirectHandler`，於跨主機 302 轉址至外部物件儲存（S3/Azure Blob）時剝離 `Authorization` Header**，否則外部物件儲存會回傳 `400 Bad Request` 並有憑證外洩風險。
- **上傳路徑**：`POST https://uploads.github.com/repos/{repo}/releases/{release_id}/assets?name={asset_name}`，設定 `Content-Type: application/gzip` 與 `Content-Length`。
- **重試與退避**：對 HTTP `429`, `500`, `502`, `503`, `504` 與 `URLError`/`TimeoutError` 最多重試 4 次（退避 `2s, 4s, 8s, 16s` ＋ jitter；若含 `Retry-After` Header 則優先遵從）。

### 4.4 專案異動檔案總覽

| 動作 | 檔案路徑 | 變更職責 |
| :---: | :--- | :--- |
| **[新增]** | `scripts/state_store.py` | 狀態資產同步引擎（純標準庫，含 pull/push/verify/prune/rollback/monthly backup） |
| **[新增]** | `data/pipeline_state.json` | 納入 Git 版控之權威狀態指標檔（取代二進位檔在 Git 內的歷史追蹤） |
| **[新增]** | `tests/test_state_store.py` | 完整離線單元與整合測試（Mock GitHub API、SQLite WAL backup、指紋去重、驟降攔截、併發衝突、回滾、轉址剝離 Auth） |
| **[修改]** | `.gitignore` | Phase 2 正式切換時加入 `data/pirates.db`、`data/pirates.db-wal`、`data/pirates.db-shm`、`data/segment_durations_manifest.json`（並保留 `!data/pipeline_state.json`） |
| **[修改]** | `.github/workflows/update-data.yml` | 管線前 `pull --assets db,durations`；驗證通過後 `push --assets db`；`git add` 目標改為 `data/pipeline_state.json` |
| **[修改]** | `.github/workflows/sync-highlights.yml` | 管線前 `pull --assets db,durations`；驗證與隱私稽核通過後 `push --assets db,durations`；`git add` 移除 `.db` 與側車檔改加 `data/pipeline_state.json` |
| **[修改]** | `.github/workflows/build-player-reel.yml` | 管線前 `pull --assets db,durations`（本流程不改寫 `.db`，若未改動則不需 `push`） |
| **[修改]** | `scripts/modal_clips_scheduler.py` | CPU 守門與 L4 GPU 啟動前執行 `state_store.py pull --assets db` |
| **[修改]** | `scripts/cloud_clips_update.py` | 拉取最新代碼後呼叫 `state_store.py pull --assets db,durations`；寫入完成後先 `state_store.py push --assets db` 再於 `git add` 白名單以 `data/pipeline_state.json` 取代 `data/pirates.db` |
| **[修改]** | `notebooks/colab_clips_auto_sync.ipynb`、`colab_pipeline_runner.ipynb`、`colab_player_reel_publish.ipynb` | clone/pull 後補上 `python scripts/state_store.py pull --assets db,durations` 步驟 |
| **[修改]** | `run_pipeline.py`、`update_all.bat`、`update_full_discovery.bat`、`run_pipeline_parse_only.bat` | 開頭檢查若本機缺少 `data/pirates.db`（或於 `.bat` `git pull` 後）自動執行 `state_store.py pull`；`.bat` 推送前先 `state_store.py push` |
| **[修改]** | `scripts/build_highlights_index.py`、`scripts/sync_yt_chapters.py` | 啟動前檢查若缺少 `data/pirates.db` 或 `data/segment_durations_manifest.json`，輸出明確指引（或依旗標自動拉取） |
| **[修改]** | `scripts/sync_colab_outputs.py`、`tests/test_sync_colab_outputs.py` | 本機同步 Colab 產出後改以 `state_store.py push --assets db` 同步快照，不再引導 `git add data/pirates.db`；同步更新對應單元測試 |
| **[修改]** | `tools/player_reel/roster.py`、`scripts/export_match_links.py`、`scripts/download_match_audios.py`、`scripts/download_match_videos.py` | 啟動檢查若缺少 `data/pirates.db`，輸出明確 `python scripts/state_store.py pull` 操作指引 |
| **[修改]** | `web/vite-plugin-local-clips.ts`、`web/src/tests/local-clips-plugin.test.ts` | 本機更新白名單同步將 `data/pirates.db` 替換為 `data/pipeline_state.json`（並於推送前呼叫 `state_store.py push`）；同步更新第 104 行測試斷言 |
| **[修改]** | `scripts/check_privacy_hygiene.py` | Phase 2 切換後將 `data/pirates.db` 與 `data/segment_durations_manifest.json` 加入「禁止被 Git 追蹤」黑名單，同時保留對本機 DB 檔案之隱私驗證 |
| **[修改]** | `tests/test_phase3_automation.py` | 同步更新 workflow 契約驗證測試，確保涵蓋 `state_store.py` 呼叫與 `pipeline_state.json` 暫存檢查 |
| **[修改]** | `AGENTS.md`、`README.md`、`ARCHITECTURE.md` | 更新架構說明、本機初次開發指令（`state_store.py pull`）與驗證閘道 |

---

## 5. 現有管線關鍵整合細節規範（防踩雷指引）

### 5.1 GitHub Actions 整合模式（以 `update-data.yml` 與 `sync-highlights.yml` 為例）
1. **權限確認**：確保 `permissions: contents: write` 已存在（`GITHUB_TOKEN` 自動具備建立／更新 Releases 與 Push `main` 權限，**零新增 Secrets**）。
2. **步驟順序（嚴格遵守順序，防止未驗算的資料汙染 Release！）**：
   ```yaml
   # Step A：管線開始前（在 actions/checkout 之後即可執行，不依賴 pip install）
   - name: 拉取最新狀態快照 (pirates.db 與時長側車)
     env:
       GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
     run: python scripts/state_store.py pull --assets db,durations

   # ...（執行既有 run_pipeline.py / highlights_sync.py / clips_pipeline.py / verify.py / check_privacy_hygiene.py）...

   # Step B：必須在 verify.py 與 check_privacy_hygiene.py 雙雙通過之後，才可推送至 Release！
   - name: 推送更新後之狀態快照至 GitHub Releases
     env:
       GITHUB_TOKEN: ${{ secrets.GITHUB_TOKEN }}
     run: python scripts/state_store.py push --assets db,durations --source "github-actions:${{ github.workflow }}" --json-summary

   # Step C：提交純文字與輕量靜態異動（嚴禁再 git add data/pirates.db 或 segment_durations_manifest.json）
   - name: 檢查並提交變更
     run: |
       git add data/pipeline_state.json web/public/ ...
       if ! git diff --cached --quiet; then
         git commit -m "chore(data): 自動更新賽事數據與狀態快照 [skip ci]"
         git push
       fi
   ```
3. **異常處理原則**：
   - 若 Step B `state_store.py push` 因為資產無變動回傳 Exit 0 且未改動 `data/pipeline_state.json`，Step C 仍正常提交其他變更；若全部無異動，`git diff --cached --quiet` 防護會避免空提交。
   - **絕不可在 `verify.py` 失敗後執行 Step B**，確保 `data-latest` 永遠只存放通過驗證閘道的合法資料庫。

### 5.2 本機開發與全新 `git clone` 體驗防呆
- 使用者新 clone 專案後本機沒有 `data/pirates.db`。為避免 `run_pipeline.py`、`src/verify.py` 或 `scripts/build_highlights_index.py` 直接報 `OperationalError: no such table`：
  - 於 `run_pipeline.py`、`scripts/build_highlights_index.py` 與 `scripts/sync_yt_chapters.py` 啟動檢查中，若偵測到目標資產缺失且 `data/pipeline_state.json` 存在，提示使用者執行 `python scripts/state_store.py pull`（並支援 `--auto-pull-state` 自動拉取）。
  - 於 `run_pipeline_parse_only.bat`、`update_all.bat`、`update_full_discovery.bat` 在 `git pull` 完成後自動加入：
    ```bat
    .venv\Scripts\python.exe scripts\state_store.py pull --assets db,durations
    if errorlevel 1 exit /b 1
    ```

### 5.3 Colab 與 Modal 兼容原則
- `scripts/cloud_clips_update.py` 執行 `git push` 前，若本地 DB 有變更，先呼叫 `state_store.py push --assets db --source cloud-clips-update`（複用既有 `GITHUB_PAT`）；若遇 **Exit Code 5（樂觀併發衝突）**，依原設計立即中止絕不強推。
- 修改 `notebooks/colab_*.ipynb` 後，**強制執行** `.venv\Scripts\python.exe -m json.tool notebooks/<name>.ipynb > $null` 確認 Notebook JSON v4 合法。

---

## 6. 失效模式、維運可觀測性與安全性設計

### 6.1 失效模式與防禦對照表（FMEA）

| 失效情境 | 潛在風險 | 本計畫強制防禦機制 |
| :--- | :--- | :--- |
| **SQLite WAL 未落盤導致壓縮毀檔** | 直接 `gzip data/pirates.db` 漏掉 `-wal` 中最新寫入，線上 DB 毀損 | `create_verified_sqlite_snapshot()` 強制透過 `sqlite3.backup()` 匯出並跑 `integrity_check` ＋ `foreign_key_check` |
| **下載中斷毀壞本機既有 DB** | 寫入到一半斷網，本機 `pirates.db` 變成殘檔 | 下載至 `%TEMP%` 暫存檔 → 雙重 SHA-256 驗算 → `quick_check` → 刪除舊 `-wal/-shm` → `os.replace()` 原子覆寫（含 Windows `PermissionError` 5 次退避重試 `0.2s–1.6s`） |
| **上傳成功但 `git push main` 失敗（孤兒資產）** | Release 多了一個未被 `pipeline_state.json` 指向的資產 | 無害安全失效（Fail-Safe）：`pipeline_state.json` 仍指向舊版有效資產，零服務中斷；下次 `prune` 會自動清理（同時永遠保護目前指標指向版本＋最新 `keep` 版） |
| **外部 Worker（Colab/Modal）與 GHA 同時 `push`** | 舊快照覆蓋剛更新完的新版 DB（Lost Update） | `push` 前檢查遠端 `data-latest` 資產清單中的最高 `r{rev}`；若 `remote_max_rev > local_pointer_rev`，直接以 Exit 5 拒絕覆寫 |
| **異常空庫／截斷庫誤推覆蓋線上** | 爬蟲失敗清空資料表後被誤推送至 Release | 內建驟降保護：`matches_count`、`players_count` 減少或 `raw_bytes` 驟降 > 20% 即以 Exit 3 阻斷（除非明確帶 `--allow-shrink`） |
| **302 轉址帶出 `Authorization` Header** | GitHub API 下載資產轉址至 S3/Azure 時帶入 Token 遭拒或洩密 | 自訂 `HTTPRedirectHandler`，跨主機轉址強制剝離 `Authorization` Header |
| **GitHub API 限流（429）或 5xx 瞬斷** | CI 排程因偶發網路異常失敗 | 指數退避重試（最多 4 次）＋ 尊重 `Retry-After`；快取命中時 0 API 呼叫 |
| **誤將 `pirates.db` 重新加入 Git 追蹤** | 日後誤下 `git add -f` 讓二進位檔死灰復燃 | Phase 2 切換後，由 `.gitignore` ＋ `check_privacy_hygiene.py` 雙重阻擋，CI 直接紅燈攔截 |

### 6.2 最低限度可觀測性設計
- **結構化摘要輸出**：`state_store.py` 每次執行結尾輸出單行 JSON 摘要（支援 `--json-summary` 同步寫入 `GITHUB_STEP_SUMMARY` 表格），必備欄位：
  - `action`（`pull|push|verify|rollback`）、`status`（`ok|skipped|failed`）、`revision`、`assets_changed`、`total_transfer_bytes`、`duration_ms`、`monthly_backup_created`、`pruned_count`、`rate_limit_remaining`。
- **關鍵告警條件**：
  - 任一非 0 退出碼（特別是 Exit 3 完整性／驟降攔截、Exit 5 併發衝突）；
  - 遠端 `X-RateLimit-Remaining < 100` 時印出 `::warning::`。

### 6.3 安全性與隱私邊界
- **Token 零洩漏**：任何 log、例外訊息或 JSON 摘要嚴禁印出 `token` 或 `Authorization` Header。
- **隱私防線不退化**：因 Public Repo 之 GitHub Releases 亦屬公開存取，**`data/pirates.db` 必須維持 100% 無未成年真實姓名**；於 `push` 推送前強制先通過 `scripts/check_privacy_hygiene.py`。
- **白名單資產保護**：`state_store.py` 採嚴格資產白名單（僅 `db` 與 `durations`），物理上不可能將 `.env`、`*.local.yaml` 或 `data/private_clip_catalog.json` 上傳至 Releases。

---

## 7. 分階段實作路線圖與驗收標準（Phased Roadmap & DoD）

> **核心策略**：採用「**Phase 1 雙寫驗證（Shadow Mode）→ Phase 2 正式卸載切換（Cutover）→ Phase 3 選配歷史瘦身**」，確保切換過程零風險、隨時可無痛回復。

### Phase 1：建立狀態存儲引擎與 Shadow Mode 雙寫驗證（建議 2–3 天）
**目標**：完成 `scripts/state_store.py` 開發、完整離線測試、初始化 `data-latest` Release 與 `data/pipeline_state.json`，並在**暫時保留 Git 追蹤**的前提下先於 CI 驗證雙寫運作正常。

- **Step-by-step 施工步驟**：
  1. 依第 0 節完成 5 項 Discovery 核查。
  2. 實作 `scripts/state_store.py`（純標準庫、完整 7 個子命令、SQLite `backup()` ＋ 內容指紋 ＋ 驟降保護 ＋ 跨主機轉址剝離 Auth）。
  3. 撰寫 `tests/test_state_store.py`，覆蓋以下必測案例：
     - SQLite WAL 模式下建立快照能完整保留尚未 checkpoint 的交易資料；
     - 損毀 SQLite 檔觸發 Exit 3 攔截；
     - 重跑寫入相同內容之 SQLite 檔產生相同 `content_fingerprint` 並跳過重複上傳；
     - `matches_count` 驟減遭防呆阻斷（帶 `--allow-shrink` 才放行）；
     - `pull` 本機 SHA-256 命中時發送 0 次 HTTP 請求；
     - `pull` 下載中途失敗／SHA-256 損毀時，本機既有 `pirates.db` 毫髮無傷；
     - `push` 偵測遠端較高 revision 觸發 Exit 5 衝突保護；
     - 跨主機 302 轉址剝離 `Authorization` Header；
     - `prune` 保留最新 `keep=5` 版且絕不刪除目前指標所指版本；
     - `rollback` 正確還原前一版與更新指標檔。
  4. 本機執行一次初始化推送，建立遠端 `data-latest` 與首個 `data-backup-2026-12` Release，產出初始 `data/pipeline_state.json`：
     ```powershell
     .venv\Scripts\python.exe scripts/state_store.py push --assets db,durations --source "local:init-adr01" --force
     .venv\Scripts\python.exe scripts/state_store.py verify --assets db,durations
     ```
  5. 於 `update-data.yml` 與 `sync-highlights.yml` 掛載 `state_store.py push`（Shadow Mode：暫不從 Git 移除 `.db`，觀察 2–3 次自動排程確認零報錯）。
- **Phase 1 驗收標準（DoD）**：
  - `pytest tests/test_state_store.py` 100% 全綠通過；
  - GitHub Releases 頁面上可見 `data-latest` 與 `data-backup-2026-12`，內含預期 `.gz` 資產；
  - 於空白暫存目錄執行 `state_store.py pull` 後，產出之 `pirates.db` 通過 `src/verify.py` 且與原檔內容 100% 一致；
  - `update-data.yml` 與 `sync-highlights.yml` 各成功跑完至少 1 次 Shadow Mode 排程。
- **可落地的第一步**：執行第 0 節 5 項 Discovery 指令，接著建立 `scripts/state_store.py` 與 `tests/test_state_store.py`。

---

### Phase 2：正式卸載切換（Cutover）與全端點接軌（建議 2–3 天）
**目標**：正式停止 Git 追蹤 `data/pirates.db` 與 `data/segment_durations_manifest.json`，所有雲端／本機管線全面改由 `state_store.py` 讀寫。

- **Step-by-step 施工步驟**：
  1. 更新 `.gitignore`，加入：
     ```gitignore
     # ADR-01: SQLite 資料庫與大型時長側車改由 GitHub Releases (data-latest) 管理
     data/pirates.db
     data/pirates.db-wal
     data/pirates.db-shm
     data/segment_durations_manifest.json
     !data/pipeline_state.json
     ```
  2. 從 Git 索引移出追蹤（**保留本機實體檔案**）：
     ```powershell
     git rm --cached data/pirates.db data/segment_durations_manifest.json
     ```
  3. 完整更新所有消費端：
     - `.github/workflows/{update-data,sync-highlights,build-player-reel}.yml`：加入開頭 `pull`，並將 `git add` 清單中的 `.db` 與側車檔替換為 `data/pipeline_state.json`。
     - `scripts/modal_clips_scheduler.py`、`scripts/cloud_clips_update.py`、`run_pipeline.py`、`scripts/build_highlights_index.py`、`scripts/sync_yt_chapters.py`。
     - `notebooks/{colab_clips_auto_sync,colab_pipeline_runner,colab_player_reel_publish}.ipynb`（並跑 `json.tool` 驗證）。
     - `update_all.bat`、`update_full_discovery.bat`、`run_pipeline_parse_only.bat`、`web/vite-plugin-local-clips.ts`。
  4. 更新 `scripts/check_privacy_hygiene.py`，將 `data/pirates.db` 與 `data/segment_durations_manifest.json` 納入「禁止被 Git 追蹤」檢查清單，並保留對本機 DB 檔案之隱私驗證。
  5. 更新 `tests/test_phase3_automation.py`、`AGENTS.md`、`README.md`、`ARCHITECTURE.md`。
  6. 執行第 10 節全套強制驗證閘道。
- **Phase 2 驗收標準（DoD）**：
  - `git ls-files data/pirates.db data/segment_durations_manifest.json` 回傳為**空**；
  - 在全新空白目錄 `git clone` 本儲存庫 → 執行 `python scripts/state_store.py pull` → 執行 `src/verify.py`、`scripts/build_highlights_index.py --offline-public-only`、`scripts/check_privacy_hygiene.py` 全部零錯誤通過；
  - 手動觸發 `update-data.yml`、`sync-highlights.yml` 各跑完一輪完整閉環，最新 commit diff **不含任何 > 100 KB 之二進位檔**，且 `deploy-web.yml` 正常部署；
  - 全套既有 Python 測試 ＋ 前端 `typecheck / test / build / legacy-scan` 全數通過。
- **可落地的第一步**：於隔離分支完成 `.gitignore`、`git rm --cached` 與全部消費端修改，並以「全新目錄 `git clone` 冒煙測試」驗證無漏網之魚後再合併 `main`。

---

### Phase 3：歷史體積監控與選配清理（依量化門檻觸發，不急於當下執行）
**目標**：僅當既有歷史已造成實質負擔時，才執行一次性歷史清理。
- **量化觸發門檻**：執行 `git count-objects -vH` 發現 `size-pack` 超過 **800 MB**，或 Actions `actions/checkout` 耗時超過 **45 秒**。
- **執行策略**：
  1. 先於外部硬碟建立完整裸庫冷備份（`git clone --mirror`）。
  2. 透過 `git filter-repo --invert-paths --path data/pirates.db --path data/segment_durations_manifest.json` 瘦身歷史並強制推送，同步重拉所有本機／Colab clone。
  3. 同步評估是否達 Cloudflare R2 升級門檻（見第 2 節）。

---

## 8. 緊急回滾 SOP（Rollback Playbook）

1. **情境 A：剛發布的 `pirates.db` 內容異常（需退回前一版資料庫）**
   ```powershell
   # 1. 檢視目前遠端保留之近 5 版資產清單
   .venv\Scripts\python.exe scripts/state_store.py status
   # 2. 一鍵回滾至前一版（或指定月度備份 --from-tag data-backup-2026-11）
   .venv\Scripts\python.exe scripts/state_store.py rollback --asset db
   # 3. 驗證資料庫並提交更新後的 data/pipeline_state.json
   .venv\Scripts\python.exe src/verify.py
   git add data/pipeline_state.json && git commit -m "revert(data): 回滾資料庫快照至前一穩定版" && git push
   ```
2. **情境 B：Phase 2 切換後發現未預期的整合問題（需完全退回 Git 追蹤模式）**
   - 直接 `git revert <Phase2_Cutover_Commit>`，再透過 `git add -f data/pirates.db data/segment_durations_manifest.json` 即可在 2 分鐘內無損回復原架構。

---

## 9. 未知項、官方配額提醒與假設變動調整指南

### 9.1 需核對官方最新規格之項目
- **GitHub Releases 單一資產體積上限與總儲存軟限制**：規劃時預設單檔上限足夠容納本專案 < 50 MB 級快照，實作前與日後容量擴張時**需核對 GitHub 官方最新規格**。
- **GitHub REST API Rate Limit**：未認證 IP、認證 PAT 與 Actions `GITHUB_TOKEN` 之每小時請求上限**需核對 GitHub 官方最新規格**（本設計透過快取命中 0 請求與每次 `push` 僅 ~4–6 次呼叫將消耗壓到極低）。

### 9.2 若預設假設與現況不符，計畫需調整之處
- **若 Repo 為 Private（非 Public）**：
  - 本機免 Token 下載將回傳 `404`；必須要求本機 `.env` 配置唯讀 `GH_TOKEN`（具 `contents: read` Fine-grained PAT），且 `state_store.py` 走 API `Accept: application/octet-stream` 路徑下載，不可走公開 `releases/download` URL。
- **若 `data/pirates.db` 未來增長至 > 100 MB**：
  - `iterdump()` 計算 `content_fingerprint` 耗時將上升至數秒以上；屆時應改為「依核心業務表之 `COUNT(*)` ＋ `MAX(rowid)` ＋ 關鍵彙總 checksum」計算快速指紋。
- **若本專案在 Phase 2 之前尚未從 OneDrive 搬出**：
  - 務必先完成本機工作目錄搬離 OneDrive；`state_store.py` 亦已預設將下載與解壓暫存檔建於系統 `%TEMP%`（非 OneDrive 同步目錄內），並於原子替換 `os.replace()` 時針對 Windows `PermissionError`／`OSError` 實作最多 5 次指數退避重試（`0.2s, 0.4s, 0.8s, 1.6s, 1.6s`）。

---

## 10. 本次實作強制驗證閘道（AGY 完成前必跑指令）

```powershell
# 1. 新增之狀態存儲引擎全套離線單元測試
.venv\Scripts\python.exe -m pytest tests/test_state_store.py

# 2. 全量既有後端測試與自動化契約測試
.venv\Scripts\python.exe -m pytest tests/test_phase3_automation.py tests/test_parse_matches.py tests/test_highlights_sync.py tests/test_cloud_clips_update.py tests/test_sync_colab_outputs.py tests/test_modal_clips_scheduler.py tests/test_roster_and_catalog.py tests/test_player_reel_publish.py

# 3. 資料庫與隱私核心驗證閘道
.venv\Scripts\python.exe scripts/state_store.py verify --assets db,durations
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
.venv\Scripts\python.exe scripts/build_highlights_index.py --offline-public-only
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py

# 4. Colab Notebooks JSON 結構驗證
.venv\Scripts\python.exe -m json.tool notebooks/colab_clips_auto_sync.ipynb > $null
.venv\Scripts\python.exe -m json.tool notebooks/colab_pipeline_runner.ipynb > $null
.venv\Scripts\python.exe -m json.tool notebooks/colab_player_reel_publish.ipynb > $null

# 5. 前端型別、測試、建置與 MWG 合規驗證（因異動 vite-plugin-local-clips.ts）
cd web
npm run typecheck
npm test
npm run build
cd ..
npx modern-web-guidance@latest legacy-scan ./web/src
```