"""Phase 3 雲端自動合併觸發與 GAS 雙分頁橋接契約測試 (tests/test_phase3_automation.py)。"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SYNC_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "sync-highlights.yml"
BUILD_REEL_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "build-player-reel.yml"
GITIGNORE_PATH = REPO_ROOT / ".gitignore"
GAS_HIGHLIGHTS_PATH = REPO_ROOT / "scripts" / "gas" / "trigger_sync_highlights.gs"
GAS_UPDATE_DATA_PATH = REPO_ROOT / "scripts" / "gas" / "trigger_update_data.gs"


def _extract_top_level_identifiers(js_text: str) -> set[str]:
    """萃取 GAS 檔案內所有頂層 `const` / `let` / `var` / `function` 識別字。"""
    names: set[str] = set()
    for match in re.finditer(r"^(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\b", js_text, re.MULTILINE):
        names.add(match.group(1))
    for match in re.finditer(r"^function\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*\(", js_text, re.MULTILINE):
        names.add(match.group(1))
    return names


def test_sync_highlights_workflow_phase3_contract() -> None:
    wf = yaml.safe_load(SYNC_WORKFLOW_PATH.read_text(encoding="utf-8"))
    on_block = wf.get("on") or wf.get(True)
    assert isinstance(on_block, dict), "sync-highlights.yml 缺少 on 區塊"

    # 1. 已開啟每 3 小時自動排程，並維持既有 concurrency 防重疊
    schedule = on_block.get("schedule")
    assert isinstance(schedule, list) and schedule
    assert schedule[0]["cron"] == "17 */3 * * *"
    assert wf["concurrency"]["group"] == "data-pipeline"
    assert wf["concurrency"]["cancel-in-progress"] is False

    # 2. workflow_dispatch inputs 數量 <= 25，且具備 3 個 Phase 3 新輸入與正確預設值
    inputs = on_block["workflow_dispatch"]["inputs"]
    assert len(inputs) <= 25
    assert inputs["auto_merge_segments"]["type"] == "boolean"
    assert inputs["auto_merge_segments"]["default"] is True
    assert inputs["merge_only"]["type"] == "boolean"
    assert inputs["merge_only"]["default"] is False
    assert inputs["writeback_sheet"]["type"] == "boolean"
    assert inputs["writeback_sheet"]["default"] is False

    # 3. 檢查關鍵步驟條件與參數
    steps = wf["jobs"]["sync-highlights"]["steps"]
    by_name = {s.get("name"): s for s in steps}

    ffmpeg_step = by_name["安裝 ffmpeg（多段精華無損合併與驗收）"]
    assert "apt-get install -y ffmpeg" in ffmpeg_step["run"]
    assert "inputs.merge_only == true" in ffmpeg_step["if"]
    assert "inputs.auto_merge_segments != false" in ffmpeg_step["if"]

    merge_only_step = by_name["僅執行 Google Drive 多段精華雲端無損合併（merge_only）"]
    assert "inputs.merge_only == true" in merge_only_step["if"]
    assert "src/highlights_merge.py" in merge_only_step["run"]
    assert "--min-stable-sec 180" in merge_only_step["run"]

    sync_step = by_name["執行 Google Drive 精華同步與 YouTube 上傳"]
    assert "inputs.merge_only != true" in sync_step["if"]
    assert sync_step["env"]["GDRIVE_BATCH_QUEUE_SHEET_ID"] == "${{ secrets.GDRIVE_BATCH_QUEUE_SHEET_ID }}"
    assert "--auto-merge" in sync_step["run"]
    assert "--merge-min-stable-sec 180" in sync_step["run"]
    assert "--writeback-sheet" in sync_step["run"]

    offline_step = by_name["執行離線配對、Track M 片段直建、驗算與靜態 JSON 匯出"]
    assert "inputs.merge_only != true" in offline_step["if"]

    detect_step = by_name["檢查精華註冊表與靜態 JSON 是否有實質異動"]
    assert "inputs.merge_only != true" in detect_step["if"]


def test_gas_trigger_sync_highlights_syntax_and_contracts() -> None:
    assert GAS_HIGHLIGHTS_PATH.is_file()
    gs_text = GAS_HIGHLIGHTS_PATH.read_text(encoding="utf-8")
    update_gs_text = GAS_UPDATE_DATA_PATH.read_text(encoding="utf-8")

    # 1. Node 語法檢查（Node v26 不直接支援 .gs 副檔名，改以 vm.Script 驗證語法）
    res = subprocess.run(
        [
            "node",
            "-e",
            "const fs = require('fs'), vm = require('vm'); new vm.Script(fs.readFileSync(process.argv[1], 'utf8'), { filename: process.argv[1] });",
            str(GAS_HIGHLIGHTS_PATH),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, f"GAS 語法檢查失敗：{res.stderr}"

    # 2. 與 trigger_update_data.gs 零頂層命名衝突（確保可同專案並存）
    hl_ids = _extract_top_level_identifiers(gs_text)
    ud_ids = _extract_top_level_identifiers(update_gs_text)
    overlap = hl_ids & ud_ids
    assert not overlap, f"GAS 頂層識別字衝突：{sorted(overlap)}"

    # 3. 必備關鍵契約
    for required in (
        "LockService.getScriptLock()",
        "new_games_queue",
        "baseball_pa_batch_queue",
        "PRIORITY_QUEUE_SHEET",
        "auto_merge_segments: true",
        "merge_only: false",
        "writeback_sheet: true",
        "ALREADY_UPLOADED",
        "TRIGGERED",
        "GmailApp.sendEmail",
        "function triggerSyncHighlights()",
        "function previewSyncHighlightsCandidates()",
        "function setupSyncHighlightsTrigger()",
        "function removeSyncHighlightsTrigger()",
        "function resetStuckTriggeredRows()",
    ):
        assert required in gs_text, f"trigger_sync_highlights.gs 缺少契約內容：{required}"
    assert "MailApp." not in gs_text, "trigger_sync_highlights.gs 應統一使用 GmailApp.sendEmail 以相容 Code.gs gmail.send scope"

    # 4. 確認 _SEGMENT_VIDEO_RE 行為與 Python 端一致：不誤判雙段主精華 _part_2.mp4
    js_probe = (
        "const m = fs.readFileSync(process.argv[1], 'utf8')"
        ".match(/const SYNC_HL_SEGMENT_VIDEO_RE =\\s*([\\s\\S]*?);/);"
        "const re = eval(m[1]);"
        "const cases = ["
        "['20260704_8943_AgV3yQK3dHY_G11_part_2.mp4', false],"
        "['20260405_8096_BH_M_mE5vsA_part01_PA01a.mp4', true],"
        "['20260405_8096_BH_M_mE5vsA_part03_PA02-PA04.mp4', true],"
        "['20260405_8096_BH_M_mE5vsA_seg001.mp4', true]"
        "];"
        "for (const [name, exp] of cases) {"
        "  if (re.test(name) !== exp) { console.error(name, re.test(name), exp); process.exit(1); }"
        "}"
    )
    js_res = subprocess.run(
        ["node", "-e", f"const fs = require('fs'); {js_probe}", str(GAS_HIGHLIGHTS_PATH)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert js_res.returncode == 0, f"GAS 碎段正則檢查失敗：{js_res.stderr}"


def test_workflows_commit_steps_guard_optional_shard_files() -> None:
    """確保 workflow 提交步驟會過濾不存在的分片檔、追蹤已刪除分片並防止空提交。"""
    sync_wf = yaml.safe_load(SYNC_WORKFLOW_PATH.read_text(encoding="utf-8"))
    sync_steps = {s.get("name"): s for s in sync_wf["jobs"]["sync-highlights"]["steps"]}
    sync_commit_run = sync_steps["提交並推送最新精華數據至 main"]["run"]

    assert "shard_files=(web/public/data/highlights_meta.json" not in sync_commit_run, (
        "不得再將未過濾的字面路徑 highlights_meta.json 直接放入 shard_files 交給 git add"
    )
    for token in (
        '[ -e "$p" ]',
        "git ls-files --deleted",
        "git add -A",
        "git diff --cached --quiet",
    ):
        assert token in sync_commit_run, f"sync-highlights.yml 提交步驟缺少防護：{token}"

    if BUILD_REEL_WORKFLOW_PATH.is_file():
        reel_wf = yaml.safe_load(BUILD_REEL_WORKFLOW_PATH.read_text(encoding="utf-8"))
        reel_steps = {s.get("name"): s for s in reel_wf["jobs"]["build-reel"]["steps"]}
        reel_commit_run = reel_steps["隱私稽核並提交個人精華登記表與公開索引"]["run"]

        for token in (
            '[ -f "$f" ]',
            "git ls-files --deleted",
            "git add -A",
            "git diff --cached --quiet",
        ):
            assert token in reel_commit_run, f"build-player-reel.yml 提交步驟缺少防護：{token}"

    gitignore_text = GITIGNORE_PATH.read_text(encoding="utf-8")
    assert "!web/public/data/highlights_meta.json" in gitignore_text
    assert "!web/public/data/highlights_*.json" in gitignore_text


def test_adr01_phase2_release_offload_contracts() -> None:
    """驗證 ADR-01 Phase 2 Cutover：.gitignore 與三支 CI 工作流程皆切換至 Releases 快照模式。"""
    gitignore_lines = [
        line.strip()
        for line in GITIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert "data/pirates.db" in gitignore_lines
    assert "data/segment_durations_manifest.json" in gitignore_lines
    assert "!data/pipeline_state.json" in gitignore_lines
    assert "!data/pirates.db" not in gitignore_lines
    assert "!data/segment_durations_manifest.json" not in gitignore_lines

    update_wf_path = REPO_ROOT / ".github" / "workflows" / "update-data.yml"
    for wf_path in (update_wf_path, SYNC_WORKFLOW_PATH, BUILD_REEL_WORKFLOW_PATH):
        wf_text = wf_path.read_text(encoding="utf-8")
        assert "scripts/state_store.py pull --assets db,durations" in wf_text, (
            f"{wf_path.name} 缺少開頭拉取狀態快照步驟"
        )

    for wf_path, job_key, commit_step_name in (
        (update_wf_path, "update-data", "提交並推送最新數據至 main"),
        (SYNC_WORKFLOW_PATH, "sync-highlights", "提交並推送最新精華數據至 main"),
    ):
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        steps = {s.get("name"): s for s in wf["jobs"][job_key]["steps"]}
        wf_raw = wf_path.read_text(encoding="utf-8")
        assert "scripts/state_store.py push" in wf_raw, f"{wf_path.name} 缺少推送狀態快照步驟"
        commit_run = steps[commit_step_name]["run"]
        assert "data/pipeline_state.json" in commit_run, f"{wf_path.name} 提交步驟缺少 data/pipeline_state.json"
        assert "data/pirates.db" not in commit_run, f"{wf_path.name} 提交步驟不可再暫存 data/pirates.db"
