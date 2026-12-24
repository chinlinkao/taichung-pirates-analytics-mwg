# Phase 5（v3.1）倉庫實測盤點與對齊紀錄

> **盤點日期**：2026-12-23  
> **依據計畫**：`IMPLEMENTATION_PLAN_PLAYER_REEL.md`（v2.0 審查修訂版）

## 1. 前端技術棧與部署環境
- **框架與工具**：Vite 6 + Vanilla TypeScript（嚴禁引入 React / Vue / Angular 等重型框架）。
- **靜態資料路徑**：`web/public/data/`（既有 `pirates.json` 與 `player-clips.json`），新公開影音索引輸出至 `web/public/data/highlights_index.json`。
- **主題與無障礙**：亮暗色由 `<meta name="color-scheme">` 與 `web/src/styles/tokens.css` 驅動，含 `.skip-link` → `#main-content`；`web/index.html` 與部署設定無阻擋 YouTube IFrame 內嵌之嚴格 CSP 或 `no-referrer`。
- **Box Score 顆粒度**：SPA 看板為單場彙總列，`web/public/gameday/*.html` 為逐打席文字紀錄頁。

## 2. 資料庫 Schema 與球員主鍵實測（`data/pirates.db`）
- **球員總數**：共 268 位，主鍵皆為 `player_uid`（`{masked_name}_{birth_ym}` 或 `coach_pitch_888`）。
- **同名不同人**：共 **17 組** 同 `masked_name` 不同 `player_uid`（例如 `蔡〇宇` 有 4 筆：`2015-11` / `2016-02` / `2017-06` / `2017-12`；`黃〇維` 有 3 筆：`2015-01` / `2015-08` / `2021-03`），跨模組與名冊解析嚴禁僅憑遮罩姓名合併。
- **教練拋打紀錄（共 4 筆，一律排除）**：
  - `coach_pitch_888`（`攻方教練拋打(不計投球成績)`）
  - `攻〇教練拋打&#40;不計投球成績&#41;_2025-01`
  - `攻〇教練拋打(不計投球成績)_2026-01`
  - `攻〇教練拋打&#40;不計投球成績&#41;_2026-01`
- **重複打席檢查**：`player_video_clips` 重複 `(match, inn, side, ev_idx)` 為 `0`；`match_events` 含「代打」為 `0`；`gemini_manifests` 重複 `(pa_id, pa_index)` 為 `0`。
- **精華影片與海盜內戰**：
  - `match_highlights` 共 97 筆紀錄，涵蓋 96 場 / 92 支獨立精華影片（含 5 場海盜內戰共用同一 `video_id`，以及 `match_id=102` 具 2 筆 `match_highlights`）。
  - 實測海盜內戰（例如 `match_id=65` vs `130`）在 `match_events` 已各自僅對自方打擊半局填入 `batter_uid`，因此逐場對齊不會重複計算。
- **既有覆蓋狀況**：`match_highlights` 96 場、`gemini_manifests` 涵蓋 92 場（皆有精華）、`match_events` 191 場、`player_video_clips` 190 場。

## 3. 既有影音管線與 Google Drive 掛載實測
- **`src/highlights_merge.py` 合併行為**：採純 `ffmpeg -f concat -c copy`，無插入片頭／片尾或轉場，基準偏移量 = `0.0s`。
- **本機掛載路徑**：`G:\我的雲端硬碟\pirates_baseball\highlights`
  - 共 **98** 個場次資料夾（排除 `uploaded` / `tmp`）。
  - `mp4_segments/`：98 / 98
  - `uploaded/*.mp4`：97 / 98
  - `pa_clips_manifest.json`：94 / 98
  - `segments_manifest.json`：92 / 98（其餘 6 場含 1 場 `concat_list.txt` 與 5 場純檔名）
  - `concat_list.txt`：77 / 98
- **真實 4 種切片型態**：
  1. `single_file`：單打席獨立檔（如 `..._part01_PA01.mp4`）。
  2. `split_subparts`：超長拆分（如 `..._part03_PA03a.mp4` + `..._part04_PA03b.mp4`，`split_subpart: true`）。
  3. `multi_pa_slice`：多打席合併（如 `PA01-PA03.mp4`、`PA_01-PA_03.mp4`、`PA_01_PA_04.mp4`）。
  4. `whole_game_slice`：僅 `part000` / `part_01` 無 PA 標記且無 `segments_manifest.json` 時，退回 `uploaded/<folder>.mp4` 整場精華按比例裁切。

## 4. 執行環境實測
- **Python 虛擬環境**：Python `3.14.5`（`.venv`）
- **關鍵套件**：`pydantic 2.14.4`、`PyYAML 6.0.4`、`Pillow 13.0.0`、`pytest 9.2.0`、`sqlite3`
- **多媒體與雲端工具**：
  - `ffmpeg 9.0.2-full_build`（內建 `zscale`、`tonemap`、`loudnorm`、`anullsrc`、`libx264`）
  - `rclone`（remote: `gdrive:`）
  - 系統 CJK 粗體字體：`C:\Windows\Fonts\msjhbd.ttc`（備援 `msjh.ttc`）
