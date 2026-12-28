---
name: baseball-pa-batch-dispatcher
description: Outer cloud batch dispatcher for youth baseball games triggered by [BASEBALL_PA_JOB], [BASEBALL_PA_NEW], [BPA_GXXX], or [BPA_NXXX] Gmail Monitor emails (or a single-game claim from dual-queue Google Sheet tabs new_games_queue / baseball_pa_batch_queue). Enforces strict single-game isolation (EXACTLY ONE game per Task), Google Drive idempotency gating, isolated VM workdirs, stop-loss limits, disk cleanup, and closed-loop status write-back to the exact sheet_name tab plus CONFIG!CONSECUTIVE_FAILS circuit-breaker updates while delegating video clipping to baseball-pa-highlight-clipper-gemini-vm (supporting single or multi-URL auto-merged games). Use when handling a [BASEBALL_PA_JOB], [BASEBALL_PA_NEW], [BPA_GXXX], or [BPA_NXXX] email or executing one queued baseball PA highlight job from Google Sheet.
---
# Baseball PA Batch Dispatcher (Cloud Dual-Queue Single-Game Worker)

Outer orchestration skill for 100% cloud-native, Google AI Pro subscription-only (`0` external paid APIs) batch execution of the dual-queue youth baseball highlight system via Google Sheet spreadsheet **`baseball_pa_batch_queue`** (tabs: priority **`new_games_queue`** `N001+`, legacy **`baseball_pa_batch_queue`** `G001`–`G170`, plus shared **`CONFIG`**) and Gemini App Gmail Monitor.

## Hard Constraints (DO NOT VIOLATE)

- **Zero External Paid APIs**: NEVER require `GEMINI_API_KEY` or any paid third-party scheduling/API endpoint. Run exclusively inside the Gemini App VM using native multimodal subagents and Google Workspace tools (`drive`, `sheets`).
- **Fixed Single-Model Rule**: Keep **one fixed primary model** throughout the entire task. NEVER switch models mid-task (prevents prompt cache invalidation and quota spikes).
- **Preserve All Core Clipper Hard Gates**: NEVER weaken `stage16_official_reconcile.py` (16 Hard Gates), `stage2a_render_highlights.py` (`count_mismatch` block; `--force-skip-audit` is forbidden when counts diverge), or `config.py` (`verify_stream_uniformity()`).
- **Strict Stage 1 & Stage 1.6 Subagent Isolation**: Follow `baseball-pa-highlight-clipper-gemini-vm` (`waves of 4`, fresh subagents only, NEVER `send_message` reuse).
- **Strict Sequential VM Execution (Max 1 Command Per Turn)**: Execute **at most ONE (1) VM bash command per turn**. NEVER run two VM commands in parallel (e.g., never launch `parse_myscore_pbp.py` and `download_drive_source.py`, or `ffprobe` and `stage0_vm_proxy.py`, concurrently—this triggers `uVM has an active operation in progress`). If you ever encounter `uVM has an active operation in progress`, wait for any active task to finish rather than immediately re-sending the command.
- **Timeout Recovery & Lingering `ffmpeg` Check（逾時續跑前必查殘留程序）**: If any VM command hits the 10-minute command timeout, **NEVER immediately re-run the same script**. First run a standalone check (`pgrep -af ffmpeg` or `ls -lh /tmp/baseball_pa_<job_id>/`) to confirm whether a background `ffmpeg` process is still writing a `.part` file; wait for it to finish or terminate it (`pkill -f ffmpeg`) before resuming so two `ffmpeg` processes never race on `.part` atomic rename (`FileNotFoundError`).
- **Standalone Core Script Commands (No `&&` / `;` Chaining & No `/dev/shm` Downloads)**: Run EVERY core Python script (`parse_myscore_pbp.py`, `download_drive_source.py`, `download_hq_source.py`, `stage0_vm_proxy.py`, `stage15_validate_and_contact_sheet.py`, `stage16_official_reconcile.py`, `stage2a_render_1080p60.py`, `stage3_lossless_segment.py`) as a **standalone single-line command**—NEVER chain them with `&&` or `;` alongside `ls`, `df`, `mkdir`, `cp`, or `ln -sf` (prevents VM `POLICY_DECISION_DENY`). NEVER write downloaded videos to `/dev/shm/raw_hq.mp4`.
- **Pre-Run `/working_dir` Space Check Before `get_skill_resources`**: Always run `df -h /working_dir` with **`Cwd: "/tmp"`** **before** calling `get_skill_resources` (prevents `mkdir` / `No space left on device` when `/working_dir` is already full). If `/working_dir` has `< 3 GB` free, remove old `/working_dir/c_*/artifacts/file_generation/ttl=63d/intermediate` folders **one standalone `rm -rf <path>` command at a time** (no `&&` / `;` chaining), protecting `skills/` and the current conversation.
- **Default All Storage to `/tmp`**: Always store working files, downloads, intermediate renders, and output deliverables under `/tmp/baseball_pa_<job_id>/` (and `/tmp/baseball_pa_<job_id>/out/`), NOT `/working_dir`, to avoid filling the `/working_dir` partition.
- **Drive Folder Constants**:
  - Target `highlights` folder ID: `1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5`
  - Parent `pirates_baseball` folder ID: `1TOsq9Azd8GyQHJBeuMXqRGlYfZ_SEYtB`
  - Per-game subfolder title: `<YYYYMMDD>_<official_game_id>_<yt_video_id>_<game_name>` (omit `<official_game_id>` when no official play-by-play record exists; for multi-URL games, use the primary/first 11-char `<yt_video_id>`).

---

## Mandatory 6-Step Execution Workflow

### Step 1: Single-Game Isolation Iron Rule（單次 Task 嚴格只處理 1 支影片）

- Every Task invocation MUST process **EXACTLY ONE (`1`)** game (which may consist of 1 or multiple YouTube URLs belonging to the same game) and then terminate cleanly so the VM is released.
- **NEVER** loop to read or claim a second `PENDING` row from **either** `new_games_queue` or `baseball_pa_batch_queue` after finishing, skipping via idempotency, or aborting a job.

### Step 2: Parse Job Parameters & Locate Exact Google Sheet Tab / Row

> **Important distinction**: The Google Spreadsheet file is named **`baseball_pa_batch_queue`**, and it contains **two queue tabs**: **`new_games_queue`** (priority, `N001+`) and **`baseball_pa_batch_queue`** (legacy, `G001`–`G170`), plus the shared **`CONFIG`** tab.

1. Parse structured `key: value` fields from the `[BASEBALL_PA_JOB]` / `[BASEBALL_PA_NEW]` / `[BPA_GXXX]` / `[BPA_NXXX]` Gmail Monitor email body:
   - `job_id`
   - `game_date` (`YYYYMMDD`)
   - `game_name`
   - `youtube_url` (may contain 1 URL or comma-separated multi-part URLs in playback order)
   - `youtube_url_2` (optional; Column P in `new_games_queue` or `baseball_pa_batch_queue` for 2-part games)
   - `yt_video_id` (primary/first 11-char YouTube ID)
   - `official_pbp_url` (optional, e.g., `https://myscore.games/show_text.php?...`)
   - `official_game_id` (optional)
   - `pure_visual` (`true` | `false`)
   - `allow_partial` (optional: `true` | `false`; Column S in `new_games_queue` or `baseball_pa_batch_queue`; default `false` when omitted)
   - `sheet_name` (exact target worksheet tab: `new_games_queue` or `baseball_pa_batch_queue`; if omitted, default to `new_games_queue` when the email subject contains `[BASEBALL_PA_NEW]` or `job_id` starts with `N`, otherwise default to `baseball_pa_batch_queue`)
   - `queue_tier` (optional: `PRIORITY` | `LEGACY`)
2. Open the Google Spreadsheet **`baseball_pa_batch_queue`**, switch to the exact tab named **`sheet_name`**, and locate the row matching `job_id` (or `yt_video_id` as fallback). **Never read or write the other queue tab by mistake.**
3. Backfill any missing fields from the located row in **`sheet_name`**—specifically check Column P (`youtube_url_2`) as well as comma-separated URLs in `youtube_url`, combine them in playback order into `youtube_urls_arg` (comma-separated, e.g., `"<url1>,<url2>"`), ensure `yt_video_id` is the primary (first) 11-char video ID, and read Column S (`allow_partial`, defaulting to `false` if blank).

### Step 3: Drive Idempotency Gate（冪等防重工檢查）

Before downloading any video or running Stage 0:

1. Query Google Drive folder `1WXrUkC_lEHX4D8NMy1aFARCPLsrY4vv5` (`pirates_baseball/highlights`, parent `1TOsq9Azd8GyQHJBeuMXqRGlYfZ_SEYtB`) for any subfolder whose name contains `<yt_video_id>`.
2. If a matching subfolder exists, inspect its contents to verify whether **BOTH** of the following are present:
   - `pa_clips_manifest.json`
   - AND either a complete highlight `.mp4` OR `mp4_segments/concat_list.txt`
3. **If complete deliverables already exist**:
   - Do **NOT** re-download or re-clip.
   - Update the row in **`sheet_name`** (NOT the other queue tab): `status = DONE`, `drive_folder_url = <folder URL>`, `error_note = ""`, `updated_at = <ISO-8601 +08:00 timestamp>` (also populate `pa_count` and `needs_review_count` from `pa_clips_manifest.json` if readable).
   - Always reset **`CONFIG!CONSECUTIVE_FAILS`** to `0`.
   - Report a concise idempotent-skip summary (including `sheet_name`) and **immediately exit the Task** (zero duplicate work).

### Step 4: Lock Sheet Status, Pre-Run Cleanup & Prepare Isolated `/tmp` Directories

1. Update the row in the exact **`sheet_name`** tab (`new_games_queue` or `baseball_pa_batch_queue`):
   - `status = RUNNING`
   - `updated_at = <current ISO-8601 timestamp in +08:00, e.g. 2026-12-18T02:30:00+08:00>`
2. **Pre-Run `/working_dir` & `/tmp` Cleanup（事前清理殘留暫存，避免磁碟爆滿）**:
   - **BEFORE calling `get_skill_resources`**, run `df -h /working_dir` with **`Cwd: "/tmp"`** (because if `/working_dir` is already 100% full, defaulting `Cwd` to `/working_dir/<conv_id>` fails on `mkdir` and `get_skill_resources` fails with `No space left on device`).
   - If `/working_dir` has **`< 3 GB` available**, delete old conversation intermediate directories (`/working_dir/c_*/artifacts/file_generation/ttl=63d/intermediate`) **one directory per standalone single-line `rm -rf <path>` command** (NEVER chain multiple `rm -rf ... && df -h`—triggers `POLICY_DECISION_DENY`). Do **NOT** delete installed `skills/` directories or the active conversation's files.
   - After clearing old `intermediate/` folders, if `/working_dir` still has `< 3 GB` free, list the largest old conversation `output/` directories and warn the user (do NOT delete other conversations' `output/` without explicit user approval).
   - Before creating working directories or downloading any video, run a **standalone single-line** cleanup command (never chained with `&&` or `;`) to remove any stale files or `.part` fragments left by previously aborted runs:
     ```bash
     rm -rf /tmp/baseball_pa_<job_id>
     ```
   - Check `/tmp` free space (`df -h /tmp`) in a separate standalone command if needed; if `/tmp` has `< 2 GB` available, clear all historical leftover job directories via a standalone `rm -rf /tmp/baseball_pa_*` (safe under single-game isolation because no other job runs concurrently in this VM).
3. Create isolated per-job paths **directly under `/tmp`** (never `/working_dir` or `/dev/shm`):
   - Working intermediate dir: `/tmp/baseball_pa_<job_id>/`
   - Output deliverables dir: `/tmp/baseball_pa_<job_id>/out/`
   - Copy `baseball-pa-highlight-clipper-gemini-vm/scripts/` into `/tmp/baseball_pa_<job_id>/scripts/` in a separate standalone setup command BEFORE running any core Python script.

### Step 5: Execute Core Clipping Pipeline & Enforce Stop-Loss Limits

Run `baseball-pa-highlight-clipper-gemini-vm` from **Stage 0 → Stage 3** sequentially (strictly **1 VM command per turn**, **no `&&` / `;` chaining** on core scripts) with the following job-level parameters and strict stop-loss limits:

1. **Stage 0 & Stage 1 HQ Configuration Selection**:
   - **Drive-First Standalone Download & Automatic YouTube Fallback**: When a cached source MP4 is found in Google Drive, run `python3 scripts/download_drive_source.py --file-id "<file_id>" --out /tmp/baseball_pa_<job_id>/raw_hq.mp4` as a **standalone command** (NEVER `/dev/shm/raw_hq.mp4` and NEVER chained with `&&` or `;`). If `download_drive_source.py` fails or hits a VM policy block (`POLICY_DECISION_DENY`, or any non-`DRIVE_AUTH_REQUIRED` failure), **automatically fall back to the YouTube `--url "<youtube_urls_arg>"` (`yt-dlp`) path** instead of aborting immediately.
   - **Split Stage 0 Pass 0A on Local/Drive Videos (Prevent 10-Minute Timeout)**: When running Stage 0 from `--input /tmp/baseball_pa_<job_id>/raw_hq.mp4` (especially for games `>= 60 min`), run Pass 0A in **3 standalone steps** so no single command approaches the 10-minute VM timeout:
     1. `python3 scripts/stage0_vm_proxy.py --input /tmp/baseball_pa_<job_id>/raw_hq.mp4 --work-dir /tmp/baseball_pa_<job_id> --step proxy --no-check-cert`
     2. `python3 scripts/stage0_vm_proxy.py --input /tmp/baseball_pa_<job_id>/raw_hq.mp4 --work-dir /tmp/baseball_pa_<job_id> --step audio --no-check-cert` (uses lossless `-c:a copy` when source audio is already AAC)
     3. `python3 scripts/stage0_vm_proxy.py --input /tmp/baseball_pa_<job_id>/raw_hq.mp4 --work-dir /tmp/baseball_pa_<job_id> --step scan --scan-only --no-check-cert`
     - If any step still times out, run a standalone `pgrep -af ffmpeg` check first and wait/terminate lingering `ffmpeg` before resuming.
   - When using YouTube fallback, pass `--url "<youtube_urls_arg>"` (comma-separated when a game has 2+ URLs) to both `stage0_vm_proxy.py` and `download_hq_source.py --out /tmp/baseball_pa_<job_id>/raw_hq.mp4` (sequentially, waiting for completion before launching the next VM command) so multi-part games are automatically downloaded and merged drift-free before chunking and rendering.
   - If `official_pbp_url` is non-empty: first run `python3 scripts/parse_myscore_pbp.py --url "<official_pbp_url>" --out /tmp/baseball_pa_<job_id>/official_pas.json` as a standalone command BEFORE Pass 0A.
   - If `pure_visual` is `true` (or audio/scoreboard is missing/unreliable, or `official_pbp_url` is empty): run Pass 0A/0B with `--pure-visual` (when needed) and **`--max-chunk-sec 150 --overlap-sec 18`**.
   - If `pure_visual` is `false` AND the video has audio + on-screen scoreboard + non-empty `official_pbp_url`: run Pass 0B with **`--max-chunk-sec 210 --overlap-sec 18`**.
2. **Stage 1 & Stage 1.6 Configuration**:
   - Dispatch **waves of 4** fresh subagents (Google AI Pro default), zero `send_message` reuse.
   - Follow all 16 Hard Gates in `stage16_official_reconcile.py`.
3. **Stage 2A & Stage 3 Configuration**:
   - Render at `CRF 17`, `preset=fast`, `keyframe-sec=2.0`, `--max-size-mb 0`.
   - Enforce Zero-Tolerance Post-Render Per-Clip Badge-vs-Action Audit.
   - In Stage 3, batch **5–8 parallel `drive:create_file` calls per tool turn** when uploading `mp4_segments/*.mp4`, `segments_manifest.json`, `concat_list.txt`, and the 4 companion files (`pa_clips_timeline.md`, `pa_clips_manifest.json`, `pa_audit_report.json`, `pa_review_grid.jpg`).
4. **Stop-Loss Limits（止損上限，防燒乾額度）**:
   - **Download / Video Unavailable**: If Drive download fails/is policy-blocked, automatically try the YouTube `--url` fallback first. Only if **BOTH** Drive and YouTube (DASH + HLS `m3u8`) downloads fail (or any YouTube part is private, deleted, or copyright-blocked with no usable Drive source) → **abort immediately** (record `[Stage 0]` error).
   - **Stage 1.6 Hard-Gate Loop Cap**: If `count_mismatch` or unresolvable Hard Gate conflicts remain after **at most 2 rounds** of conflicted half-inning re-audit → **abort immediately** (NEVER pass `--force-skip-audit` to bypass `count_mismatch` and NEVER retry indefinitely).
   - **Stage 2A Spot-Check Cap**: If Zero-Tolerance Post-Render Audit detects a defect, allow **at most 1 round** of targeted `stage2a_render_1080p60.py --only-pas ...` fix; if still failing → **abort immediately**.
5. **Partial-Source Mode（僅限 `allow_partial: true` 局部放行例外）**:
   - ONLY when `allow_partial` is explicitly `true` (via email body OR Column S in `sheet_name`):
     - **Stage 0**: If the source video has head truncation, tail truncation, or mid-game blackout (and no `youtube_url_2` / part補檔 exists), do **NOT** abort at Stage 0. Record the actual covered inning range and the exact missing official PA indices/reason.
     - **Stage 1.6**: Write `"allow_partial": true`, `"truncated_source": true`, and `"missing_official_pas_by_inning"` (mapping each affected half-inning to `{"missing_indices": [<1-based ints>], "reason": "<具體截斷或黑屏原因>"}`) into `pa_clips_manifest.json`, then run `stage16_official_reconcile.py --allow-partial ...`. Every captured clip **MUST** keep accurate `official_batter` and `inning_half_guess` (so downstream LCS DP aligns accurately without shifting), and **NEVER** emit fake clips for missing PAs. Complete half-innings remain under all 16 Hard Gates.
   - When `allow_partial` is `false` or omitted, keep ALL original hard gates and stop-loss rules completely unchanged.

### Step 6: Mandatory Disk Cleanup & Closed-Loop Sheet Write-Back

**ALWAYS execute cleanup before finishing, whether the job succeeded or failed (unless VM command execution is policy-blocked):**

1. **Disk Cleanup**:
   ```bash
   rm -rf /tmp/baseball_pa_<job_id>
   ```
2. **Closed-Loop Sheet & Circuit-Breaker Write-Back** (ALWAYS update the task row in the exact **`sheet_name`** tab from Step 2, and ALWAYS update **`CONSECUTIVE_FAILS`** in the shared **`CONFIG`** tab):
   - **Case A — Success with zero blind spots (`needs_review_count == 0`)**:
     - Row in `sheet_name`: `status = DONE`, `drive_folder_url = <Drive folder URL>`, `pa_count = <int>`, `needs_review_count = 0`, `error_note = ""`, `updated_at = <ISO-8601 +08:00>`.
     - `CONFIG` tab: set `CONSECUTIVE_FAILS = 0`.
   - **Case B — Success with blind-spot review items (`needs_review_count > 0`)**:
     - Row in `sheet_name`: `status = NEEDS_REVIEW`, `drive_folder_url = <Drive folder URL>`, `pa_count = <int>`, `needs_review_count = <int>`, `error_note = "含待確認打席，詳見 pa_audit_report.json"`, `updated_at = <ISO-8601 +08:00>`.
     - `CONFIG` tab: set `CONSECUTIVE_FAILS = 0` (normal completion; must NOT trigger circuit breaker).
   - **Case B2 — Partial-Source Success (`allow_partial == true`, completed captured PAs)**:
     - Row in `sheet_name`: **ALWAYS** set `status = NEEDS_REVIEW` (even if `needs_review_count == 0`), `drive_folder_url = <Drive folder URL>`, `pa_count = <captured int>`, `needs_review_count = <int>`, `error_note = "[ALLOW_PARTIAL] <實剪數>/<官網總數> PA，原片缺漏：<缺漏局數/打席範圍>"`, `updated_at = <ISO-8601 +08:00>`.
     - `CONFIG` tab: set `CONSECUTIVE_FAILS = 0` (normal completion; must NOT trigger circuit breaker).
   - **Case C — Failure / Stop-Loss Abort**:
     - Row in `sheet_name`: `status = FAILED`, `error_note = "[Stage X] <具體錯誤原因>"`, `updated_at = <ISO-8601 +08:00>`.
     - `CONFIG` tab: read current `CONSECUTIVE_FAILS`, increment by `1` (`CONSECUTIVE_FAILS + 1`), and write back.

3. Output a concise final summary (`sheet_name`, `job_id`, final status, PA counts, Drive folder URL, and cleanup confirmation) and **stop immediately** (do NOT inspect or claim another row from either queue tab).