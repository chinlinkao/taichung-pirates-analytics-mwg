# 已上傳 YouTube 精華賽事 — Gemini App Skill 重新剪輯標準作業程序（SOP）

> **適用對象**：專案維護者與 AI Coding Agent  
> **建立日期**：2026-12-26  
> **實戰驗證範例**：`G069`（`2026-04-11` 臺中 U8 G9，原片 `4tHNXQOtV9c`，舊版精華 `iv8Ua_mJo-M`）  
> **關聯文件**：[GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md](GEMINI_HIGHLIGHTS_AUTOMATION_SETUP.md)、[HIGHLIGHTS_AUTO_UPLOAD_SETUP.md](HIGHLIGHTS_AUTO_UPLOAD_SETUP.md)、[AGENTS.md](../AGENTS.md)

---

## 一、適用情境與 5 大防踩雷鐵則

當某場比賽**已經完成精華剪輯、合併並上傳至 YouTube 且同步至戰情看板**，但因以下原因需要透過 Gemini App Skill **整場重新剪輯並覆蓋**時，請依本 SOP 執行：

- 舊版剪輯發生片段截斷、跨棒錯位、漏抓打席或音畫異常；
- Gemini App Skill 修正規則後，需針對受影響場次重新產出 `pa_clips_manifest.json` 與高畫質分段。

### 5 大防踩雷鐵則

1. **Skill 異動僅限本專案 `gemini_skills/`**：若需調整剪輯或派發 Skill，**嚴禁修改其他專案資料夾的程式**；一律在本專案 `gemini_skills/` 內修正、跑完 Stage 1.5 + Stage 1.6 連動驗證並重打包 `.zip`，再手動上傳覆蓋至 Gemini App。
2. **舊 Drive 資料夾必須「改名去掉 `<RAW_YT_ID>`」且「移出 `highlights/`」**：
   - 僅改名但留在 `highlights/` 內 → 仍會被 `src/highlights_sync.py` 與 `src/highlights_merge.py` 掃到舊 `mp4_segments/` 或舊 `pa_clips_manifest.json`。
   - 僅移出但沒改名（或放著同名）→ 若只改到部分流程仍可能觸發誤判；雙重處理最安全（亦可直接移至垃圾桶）。
3. **必須先移除 `data/highlight_videos.json` 內的舊 `<OLD_HL_YT_ID>` 登記**：`src/highlights_sync.py` 會依 `drive_file_name` 判斷是否重複上傳；若未除名，重剪合併出同名 `.mp4` 時會被 `[SKIP] 已登記於註冊表，略過重複上傳`，看板將繼續播放舊版截斷影片。
4. **必須手動刪除 SQLite `highlight_videos` 表的舊孤兒列**：`src/highlights_match.py` 只會全量重建 `match_highlights` 關聯表，**不會**自動刪除 `highlight_videos` 表中的舊 `<OLD_HL_YT_ID>` 列（會導致 `verify.py` 影片總數與 JSON 差 1 筆）。
5. **遵守 ADR-01 狀態快照同步規範**：本地重建完 DB 與索引後，`data/pirates.db` 與 `data/segment_durations_manifest.json` **不可**加入 Git；必須透過 `scripts/state_store.py push` 同步至 GitHub Releases，並確認 `verify --assets db,durations` 通過後再將指標檔 `data/pipeline_state.json` 與靜態 JSON 一併 `git push origin main`。

### 端到端重切流程圖

```mermaid
flowchart TD
    S0["0. 盤點 4 組關鍵 ID\nJOB_ID / RAW_YT_ID / OLD_HL_YT_ID / OLD_DRIVE_ID"] --> S1["1. CONFIG!STATUS = PAUSED\n如有改 Skill：修正並重打包 zip\n上傳覆蓋至 Gemini App"]
    S1 --> S2["2. Google Drive 舊資料夾\n改名移除 RAW_YT_ID\n並移出 highlights 至 pirates_baseball"]
    S2 --> S3["3. Google Sheet 重置目標列\nI=PENDING, J=0, 清 K/L/M/Q/R\n寫入 N/O 備註與時間"]
    S3 --> S4["4. 本地清理舊紀錄 iv8/OLD_HL_YT_ID\n刪 SQLite 孤兒列 + 重建驗證\nstate_store push (db, durations) + git push main"]
    S4 --> S5["5. 待執行中任務結束後\nCONFIG!STATUS 切回 ACTIVE\n派工重跑目標場次"]
    S5 --> S6["6. 驗收新版 pa_audit_report / manifest\n觸發或等待 sync-highlights.yml\n自動合併、上傳新 YT、部署 Pages"]
    S6 --> S7["7. 手動至 YouTube Studio 刪除舊片\n視需要清理封存的舊 Drive 資料夾"]
```

> **順序彈性**：步驟 4（本地清理並 `push main`）可在 Gemini App 重跑**期間**同步完成，只要確保它在 `sync-highlights.yml` 合併上傳新版影片**之前**已推上 `origin/main` 即可。

---

## 二、需要調整的檔案與雲端資源總覽表

| 層級 | 資源／檔案路徑 | 調整方式 | 調整目的 |
| :--- | :--- | :--- | :--- |
| **Google Sheet** | `CONFIG` 分頁 `STATUS` | 暫改 `PAUSED`，新版 Skill 上傳且舊任務結束後改回 `ACTIVE` | 避免在更新 Skill 前誤派剛重置的場次（**不影響**已在執行的任務） |
| **Google Sheet** | `baseball_pa_batch_queue` 或 `new_games_queue` 目標列 | `I=PENDING`、`J=0`、清空 `K/L/M/Q/R`、更新 `N/O` | 重新排入派工佇列並清除舊精華連結與合併狀態 |
| **Google Drive** | `highlights`（`1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5`）底下舊場次資料夾 | 改名移除 `<RAW_YT_ID>`，並移至上層 `pirates_baseball`（`1TOsq9Azd8GyQHJBeuMXqRGlYfZ_SEYtB`）或移至垃圾桶 | 解除 Dispatcher 冪等防重工跳過，並避免合併／同步腳本掃到舊檔 |
| **YouTube Studio** | 舊版不公開精華影片 `<OLD_HL_YT_ID>` | 手動刪除（可等新版上傳成功後再刪） | 避免頻道殘留舊版截斷影片 |
| **Skill 封裝（如有改）** | `gemini_skills/baseball-pa-highlight-clipper-gemini-vm/` 及對應 `.zip` | 修正、驗證、重打包 `.zip`、Commit 並上傳 Gemini App | 防止重切後再觸發同一 Bug |
| **本機／Git 註冊表** | `data/highlight_videos.json` | 移除 `videos["<OLD_HL_YT_ID>"]` | 防止 `highlights_sync.py` 誤判已登記而 `[SKIP]` 上傳 |
| **本機／Git 註冊表** | `data/yt_chapter_backfill_state.json` | 移除 `"<OLD_HL_YT_ID>"`（若存在） | 清除舊影片章節回填紀錄 |
| **本機／Git 註冊表** | `data/gemini_manifests/manifest_index.json` | 移除 `files["<OLD_MANIFEST_DRIVE_ID>"]`（若存在） | 清除舊 Drive manifest 檔案索引 |
| **ADR-01 快照（不入 Git）** | `data/pirates.db` | 執行 `src/highlights_match.py` 後，手動 `DELETE FROM highlight_videos WHERE video_id = '<OLD_HL_YT_ID>'` | 清除 `match_highlights` 關聯與 `highlight_videos` 孤兒列 |
| **ADR-01 快照（不入 Git）** | `data/segment_durations_manifest.json` | 由 `scripts/build_highlights_index.py` 自動更新，若有實質異動須一併 `state_store.py push --assets durations` | 維持本機／CI 側車與 `highlights_*.json` 一致 |
| **自動衍生（需 Commit）** | `data/highlight_match_mapping_report.csv`、`web/public/data/highlights_*.json`、`web/public/data/pirates.json`、`data/pipeline_state.json` | 由腳本自動重建與 `state_store.py push` 更新 | 對齊資料庫、前端靜態資料與 Release 快照指標 |

---

## 三、事前盤點 4 個關鍵 ID

在動手前，先查明以下 4 組識別碼（下文均以佔位符表示）：

| 佔位符 | 說明與查詢來源 | `G069` 範例值 |
| :--- | :--- | :--- |
| `<JOB_ID>` | Google Sheet 佇列 `A` 欄（`job_id`）及對應工作表分頁 `<SHEET_NAME>` 與列號 `<ROW>` | `G069`（`baseball_pa_batch_queue` 第 70 列） |
| `<RAW_YT_ID>` | 原完整比賽 YouTube 11 碼影片 ID（佇列 `E` 欄 `yt_video_id`） | `4tHNXQOtV9c` |
| `<OLD_HL_YT_ID>` | 已上傳的舊版精華 YouTube 11 碼影片 ID（`data/highlight_videos.json` 或佇列 `Q` 欄） | `iv8Ua_mJo-M` |
| `<OLD_DRIVE_FOLDER_ID>` | 舊版 Google Drive 場次子資料夾 ID（佇列 `M` 欄 `drive_folder_url`） | `1UvOTrOXYcs57bAFxEbNunCi170wh3AcG` |
| `<OLD_MANIFEST_DRIVE_ID>` | `data/gemini_manifests/manifest_index.json` 中對應 `<RAW_YT_ID>` 的 `drive_file_id` | `1Hgm7y9IC_2YO8gHmxId1lpePBwoc8dwf` |

---

## 四、五階段標準作業步驟

### 階段一：暫停新派工與更新 Gemini Skill（如有需要）

1. **將試算表 `CONFIG!STATUS` 改為 `PAUSED`**（試算表 ID：`1SGOy0rV15FI-I3CM9ooWjvGkgyzXvIY3Va4sw-rOY8M`）。
   - **對執行中任務的影響**：**無**。Gemini App 任務啟動後不會再讀 `CONFIG!STATUS`，且腳本在執行前已複製到 `/tmp/baseball_pa_<job_id>/scripts/`；結束時只會回寫結果列與 `CONFIG!CONSECUTIVE_FAILS`，不會覆蓋 `PAUSED`。
   - **唯一提醒**：`PAUSED` 期間 `Code.gs` 不會執行 `STALE_MINUTES` 超時檢查；若當下執行中的任務異常卡死，需手動確認後再切回 `ACTIVE`。
2. **（僅當需要修 Skill 時）** 在本專案 `gemini_skills/baseball-pa-highlight-clipper-gemini-vm/` 修正並通過驗證後，重新打包 `gemini_skills/baseball-pa-highlight-clipper-gemini-vm.zip`（維持與資料夾 1:1 SHA-256 一致），手動上傳覆蓋至 Gemini App。

---

### 階段二：更名封存並移出 Google Drive 舊資料夾

> 同時滿足「防 Gemini 派發器冪等跳過（去掉 `<RAW_YT_ID>`）」與「防 `sync-highlights.yml` 誤掃舊片段（移出 `highlights/`）」，且保留原檔供比對回溯。

```powershell
@'
import sys, json
sys.path.insert(0, ".")
from dotenv import load_dotenv
load_dotenv(".env", override=False)
from src.highlights_sync import build_google_credentials, DRIVE_SCOPES
from googleapiclient.discovery import build

OLD_FOLDER_ID = "<OLD_DRIVE_FOLDER_ID>"
RAW_YT_ID = "<RAW_YT_ID>"
JOB_ID = "<JOB_ID>"
HIGHLIGHTS_FID = "1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5"
PIRATES_ROOT_FID = "1TOsq9Azd8GyQHJBeuMXqRGlYfZ_SEYtB"

creds = build_google_credentials(scopes=DRIVE_SCOPES)
drive = build("drive", "v3", credentials=creds)

meta = drive.files().get(fileId=OLD_FOLDER_ID, fields="id, name, parents, trashed", supportsAllDrives=True).execute()
old_name = meta["name"]
new_name = old_name.replace(f"{RAW_YT_ID}_", f"{JOB_ID}_").replace(RAW_YT_ID, JOB_ID)
if not new_name.startswith("_archived_truncated_"):
    new_name = f"_archived_truncated_{new_name}"
assert RAW_YT_ID not in new_name

updated = drive.files().update(
    fileId=OLD_FOLDER_ID,
    body={"name": new_name},
    addParents=PIRATES_ROOT_FID,
    removeParents=HIGHLIGHTS_FID,
    fields="id, name, parents, trashed",
    supportsAllDrives=True,
).execute()
print("UPDATED:", json.dumps(updated, ensure_ascii=False))

hits = drive.files().list(
    q=f"'{HIGHLIGHTS_FID}' in parents and name contains '{RAW_YT_ID}' and trashed = false",
    fields="files(id, name)",
    supportsAllDrives=True,
    includeItemsFromAllDrives=True,
).execute().get("files", [])
print("Remaining active folders under highlights:", hits)
assert len(hits) == 0
'@ | .venv\Scripts\python.exe -
```

---

### 階段三：重置 Google Sheet 佇列目標列

依 `A`–`R` 欄 schema，先核對 `A<ROW>` 確實等於 `<JOB_ID>`，再僅覆寫必要欄位：

| 欄位 | 欄名 | 重設值 |
| :---: | :--- | :--- |
| `I` | `status` | `PENDING` |
| `J` | `attempts` | `0` |
| `K` | `pa_count` | `""`（清空） |
| `L` | `needs_review_count` | `""`（清空） |
| `M` | `drive_folder_url` | `""`（清空） |
| `N` | `error_note` | `重切：<原因簡述>（舊 Drive 資料夾已更名並移出 highlights）` |
| `O` | `updated_at` | 台北時區 ISO-8601（例如 `2026-12-26T20:29:08+08:00`） |
| `Q` | `yt_highlight_url` | `""`（清空；原本已有值時必清，避免後續誤以為已上傳） |
| `R` | `merge_status` | `""`（清空） |

> 確認新版 Skill 已上傳至 Gemini App、且原本執行中的任務已寫回完成狀態後，即可將 `CONFIG!STATUS` 切回 `ACTIVE` 讓 `Code.gs` 派工重跑。

---

### 階段四：本地／Git 清理舊版精華紀錄並推送（須在 `sync-highlights.yml` 合併新檔前完成）

#### 4.1 同步遠端 `main` 與最新 DB 快照
```powershell
git pull --rebase origin main
.venv\Scripts\python.exe scripts/state_store.py pull --assets db,durations
```

#### 4.2 移除舊版 `<OLD_HL_YT_ID>` 註冊表項目與舊 manifest 索引
```powershell
@'
import json
from pathlib import Path

OLD_HL_YT_ID = "<OLD_HL_YT_ID>"
OLD_MANIFEST_DRIVE_ID = "<OLD_MANIFEST_DRIVE_ID>"

def write_json_lf(path: Path, obj: dict) -> None:
    text = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    path.write_bytes(text.replace("\r\n", "\n").encode("utf-8"))

p_hl = Path("data/highlight_videos.json")
d_hl = json.loads(p_hl.read_text(encoding="utf-8"))
assert d_hl.get("videos", {}).pop(OLD_HL_YT_ID, None) is not None
write_json_lf(p_hl, d_hl)

p_ch = Path("data/yt_chapter_backfill_state.json")
if p_ch.exists():
    d_ch = json.loads(p_ch.read_text(encoding="utf-8"))
    target = d_ch["videos"] if isinstance(d_ch.get("videos"), dict) else d_ch
    if target.pop(OLD_HL_YT_ID, None) is not None:
        write_json_lf(p_ch, d_ch)

p_mi = Path("data/gemini_manifests/manifest_index.json")
if p_mi.exists():
    d_mi = json.loads(p_mi.read_text(encoding="utf-8"))
    if d_mi.get("files", {}).pop(OLD_MANIFEST_DRIVE_ID, None) is not None:
        write_json_lf(p_mi, d_mi)
print("[OK] 已移除舊版 JSON 註冊表與 manifest 索引項目")
'@ | .venv\Scripts\python.exe -
```

#### 4.3 重建配對、刪除 SQLite 孤兒列並執行全套驗證閘道
```powershell
.venv\Scripts\python.exe src/highlights_match.py

@'
import sqlite3
OLD_HL_YT_ID = "<OLD_HL_YT_ID>"
conn = sqlite3.connect("data/pirates.db")
conn.execute("PRAGMA foreign_keys = ON;")
cur = conn.execute("DELETE FROM highlight_videos WHERE video_id = ?", (OLD_HL_YT_ID,))
assert cur.rowcount == 1, f"預期刪除 1 筆，實際={cur.rowcount}"
assert not conn.execute("PRAGMA foreign_key_check;").fetchall()
conn.commit()
conn.close()
print("[OK] 已清除 SQLite highlight_videos 孤兒列")
'@ | .venv\Scripts\python.exe -

.venv\Scripts\python.exe scripts/build_highlights_index.py
.venv\Scripts\python.exe src/verify.py
.venv\Scripts\python.exe src/export_json.py
.venv\Scripts\python.exe scripts/check_privacy_hygiene.py
git grep "<OLD_HL_YT_ID>" -- data/ web/public/data/
```
- 最後一行 `git grep` 必須**無任何輸出**（Exit 1）。
- 若僅做小幅修正且不需更新 `highlights_*.json`，可先檢視 `build_highlights_index.py` 是否同步修改了 `data/segment_durations_manifest.json`（通常在 `local_probe` 模式下會連帶更新）。

#### 4.4 推送 ADR-01 快照並確認驗證通過
```powershell
# 先只推 db；若隨後 verify 報 durations hash 不符，再檢查是否一併推送 durations
.venv\Scripts\python.exe scripts/state_store.py push --assets db --source "local:cleanup-reclip-<JOB_ID>"
.venv\Scripts\python.exe scripts/state_store.py verify --assets db,durations
```
- 若 `verify` 提示 `[durations]` 不符，先以 `.venv\Scripts\python.exe scripts/state_store.py push --assets durations --source "local:cleanup-reclip-<JOB_ID>" --dry-run` 確認是否為實質異動；確認合理後執行 `push --assets durations` 並再跑一次 `verify --assets db,durations` 直到回傳 `"status": "ok"`。

#### 4.5 精準暫存並推送 `origin/main`
```powershell
git diff --name-only
git add -- data/highlight_videos.json data/yt_chapter_backfill_state.json data/highlight_match_mapping_report.csv data/gemini_manifests/manifest_index.json data/pipeline_state.json web/public/data/pirates.json web/public/data/highlights_index.json web/public/data/highlights_2025.json web/public/data/highlights_2026.json web/public/data/highlights_meta.json
git commit -m "chore(highlights): 移除舊版 <JOB_ID> 精華紀錄 <OLD_HL_YT_ID> 以利重切覆蓋"
git push origin main
```
> 切勿使用 `git add -A` 或誤加未追蹤目錄（例如 `gemini_skills/` 解壓資料夾、`reel_recipe_*.json`）。

---

### 階段五：重跑完成後的驗收與閉環收尾

1. **驗收新版剪輯品質**：
   - 開啟新 Drive 資料夾內的 `pa_audit_report.json` 與 `pa_clips_manifest.json`，確認原本異常的打席區間、總數與 `needs_review_count` 已修正（且無異常集中之固定長度截斷）。
   - 若 Google Sheet 仍為 `NEEDS_REVIEW` 且剩餘提醒皆屬已知非實質誤報（如原片先天缺錄、U8 單局 9 棒計分板卡住），手動抽看關鍵片段無誤後再改標 `DONE`／`needs_review_count=0`。
2. **觸發／等待雲端閉環同步（`sync-highlights.yml`）**：
   - 確認階段四已推上 `origin/main` 後，等待 GAS 定時觸發（每 30 分鐘）或直接至 GitHub Actions 手動觸發 `sync-highlights.yml`。
   - 該流程將自動：無損合併新版 `mp4_segments/` → 上傳新版 YouTube 精華（取得新 YT ID）→ 回寫 Sheet `Q`/`R` 欄（`MERGED_UPLOADED`）→ 覆蓋 `data/gemini_manifests/<RAW_YT_ID>.json` → 重跑 Track M 與 `state_store.py push` → 部署 GitHub Pages。
3. **最終手動清理**：
   - 到 YouTube Studio 確認新版精華可正常播放後，刪除舊版不公開影片 `<OLD_HL_YT_ID>`。
   - 確認無需回溯比對後，可將 `pirates_baseball/` 底下的 `_archived_truncated_...` 舊 Drive 資料夾移至垃圾桶釋放空間。

---

## 五、快速檢查清單（Checklist）

- [ ] 已記錄 `<JOB_ID>`、`<RAW_YT_ID>`、`<OLD_HL_YT_ID>`、`<OLD_DRIVE_FOLDER_ID>`、`<OLD_MANIFEST_DRIVE_ID>`
- [ ] `CONFIG!STATUS` 已暫改 `PAUSED`（若有改 Skill，已更新本專案 `.zip` 並覆蓋上傳至 Gemini App）
- [ ] 舊 Drive 資料夾已**改名去掉 `<RAW_YT_ID>`** 且**移出 `highlights/`**（查詢剩餘筆數 = `0`）
- [ ] Google Sheet 佇列列已重置（`I=PENDING`、`J=0`、`K/L/M/Q/R` 清空、`N/O` 更新）
- [ ] `data/highlight_videos.json`、`data/yt_chapter_backfill_state.json`、`data/gemini_manifests/manifest_index.json` 已清除舊項目
- [ ] SQLite `highlight_videos` 舊孤兒列已刪除（`PRAGMA foreign_key_check` 無誤）
- [ ] `highlights_match.py`、`build_highlights_index.py`、`verify.py`、`export_json.py`、`check_privacy_hygiene.py` 全數通過，且 `git grep <OLD_HL_YT_ID>` 為 `0` 筆
- [ ] `state_store.py verify --assets db,durations` 回傳 `"status": "ok"`
- [ ] 清理變更已 Commit 並 `git push origin main`
- [ ] 重跑完畢且新版已於 YouTube 與戰情看板上線後，已手動刪除舊 YT 影片 `<OLD_HL_YT_ID>`
