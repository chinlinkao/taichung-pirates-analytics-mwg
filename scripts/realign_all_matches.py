"""本機一鍵全庫三軌時間軸重算、審核頁重建與 Drive 同步工具 (scripts/realign_all_matches.py)。

用途：
- 當三軌對齊演算法（clips_scorebug / clips_asr / clips_vlm_fallback / clips_pipeline / match_events）更新後，
  於本機重用既有快取（video_timelines / transcripts / vlm_cache / raw_html）快速重算全庫場次。
- 自動執行備份、全庫重算、主資料 JSON 匯出、180 份 Gameday 審核頁重建、Before vs After 量化對照，
  並可選擇性將最新 pirates.db 與 player-clips.json 原子同步至 Google Drive。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.analyze_colab_realign import analyze_databases, export_diff_csv, render_markdown_report  # noqa: E402
from scripts.sync_colab_outputs import (  # noqa: E402
    DEFAULT_DRIVE_DATA_DIR,
    atomic_copy_file,
    compute_sha256,
    inspect_db_summary,
    validate_player_clips_json,
)
from src.db import DEFAULT_DB_PATH  # noqa: E402
from src.export_clips_json import DEFAULT_CLIPS_OUTPUT_PATH  # noqa: E402

DEFAULT_AUDIT_SUMMARY_PATH = ROOT / "data" / "review_pages" / "all_matches_audit_summary.json"
DEFAULT_BACKUP_DIR = ROOT / "data" / "poc_eval"


def _parse_match_ids(raw: Optional[str]) -> Optional[list[int]]:
    if not raw or not raw.strip():
        return None
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def _count_target_matches(db_path: Path, since_date: str, match_ids: Optional[list[int]]) -> dict[str, int]:
    """以唯讀方式統計目標場次與快取數量。"""
    resolved = db_path.resolve()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        where = ["m.boxscore_url IS NOT NULL", "m.pbp_url IS NOT NULL", "m.match_date_iso >= ?"]
        params: list[Any] = [since_date]
        if match_ids:
            ph = ",".join("?" for _ in match_ids)
            where.append(f"m.id IN ({ph})")
            params.extend(match_ids)

        total_rows = conn.execute(
            f"SELECT COUNT(*) FROM matches m WHERE {' AND '.join(where)}",
            params,
        ).fetchone()[0]
        pbp_rows = conn.execute(
            f"""
            SELECT COUNT(DISTINCT m.id)
            FROM matches m
            INNER JOIN match_events me ON me.match_id = m.id
            WHERE {' AND '.join(where)}
            """,
            params,
        ).fetchone()[0]
        clips_rows = conn.execute(
            f"""
            SELECT COUNT(*)
            FROM player_video_clips c
            JOIN matches m ON m.id = c.match_id
            WHERE {' AND '.join(where)}
            """,
            params,
        ).fetchone()[0]
        return {
            "matches_with_urls": int(total_rows),
            "matches_with_pbp": int(pbp_rows),
            "existing_clips": int(clips_rows),
        }
    finally:
        conn.close()


def _load_audit_totals(summary_path: Path) -> Optional[dict[str, Any]]:
    if not summary_path.is_file():
        return None
    try:
        data = json.loads(summary_path.read_text(encoding="utf-8"))
        totals = data.get("totals")
        return dict(totals) if isinstance(totals, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _run_subprocess(cmd: list[str], step_title: str) -> float:
    """執行子程序並即時串流輸出，回傳耗時秒數。"""
    print(f"\n{'=' * 70}", flush=True)
    print(f"▶ {step_title}", flush=True)
    print(f"  指令: {' '.join(cmd)}", flush=True)
    print(f"{'=' * 70}", flush=True)
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    t0 = time.perf_counter()
    subprocess.run(cmd, cwd=str(ROOT), env=env, check=True)
    elapsed = time.perf_counter() - t0
    print(f"✔ 完成 {step_title}（耗時 {elapsed:.1f}s）", flush=True)
    return elapsed


def _build_pipeline_cmd(
    *,
    python_exe: str,
    mode: str,
    since_date: str,
    match_ids_raw: Optional[str],
    db_path: Path,
    json_output: Path,
) -> list[str]:
    cmd = [
        python_exe,
        "-u",
        "src/clips_pipeline.py",
        "--since",
        since_date,
        "--asr-mode",
        "voice_first",
        "--vlm-mode",
        "blind_only",
        "--force-realign",
        "--reset-vlm",
        "--db",
        str(db_path),
        "--output",
        str(json_output),
    ]
    if mode == "cache-only":
        cmd.append("--align-only")
    else:
        cmd.append("--parse-only")
    if match_ids_raw and match_ids_raw.strip():
        cmd.extend(["--match-ids", match_ids_raw.strip()])
    return cmd


def _print_audit_comparison(
    before_totals: Optional[dict[str, Any]],
    after_totals: Optional[dict[str, Any]],
) -> None:
    if not after_totals:
        print("\n⚠️ 找不到最新 all_matches_audit_summary.json，略過審核總表對照。", flush=True)
        return
    print("\n" + "=" * 70, flush=True)
    print("📊 全庫審核總表 Before vs After 對照", flush=True)
    print("=" * 70, flush=True)
    keys = (
        ("generated_matches", "涵蓋場次"),
        ("total_events", "總文字事件"),
        ("total_clips", "總影片片段"),
        ("total_error", "Error 數"),
        ("total_warning", "Warning 數"),
        ("total_info", "Info 數"),
        ("total_missing_clips", "漏抓事件數"),
        ("matches_with_error", "含 Error 場次"),
        ("matches_clean", "零異常場次"),
    )
    for k, label in keys:
        a_val = after_totals.get(k)
        if before_totals and k in before_totals and isinstance(before_totals[k], int) and isinstance(a_val, int):
            b_val = before_totals[k]
            diff = a_val - b_val
            sign = f"+{diff}" if diff > 0 else str(diff)
            print(f"  - {label:12s}: {b_val} -> {a_val} ({sign})", flush=True)
        else:
            print(f"  - {label:12s}: {a_val}", flush=True)


def _sync_outputs_to_drive(
    *,
    db_path: Path,
    clips_json_path: Path,
    drive_data_dir: Path,
) -> None:
    """驗證本機檔案無損後，原子複製 pirates.db 與 player-clips.json 至 Google Drive。"""
    print("\n" + "=" * 70, flush=True)
    print(f"☁️ 同步最新資料庫與影片 JSON 至 Google Drive: {drive_data_dir}", flush=True)
    print("=" * 70, flush=True)

    if not drive_data_dir.is_dir():
        raise FileNotFoundError(f"找不到 Google Drive 目標目錄：{drive_data_dir}")

    db_summary = inspect_db_summary(db_path)
    if not db_summary.get("valid"):
        raise RuntimeError(f"本機資料庫完整性檢查失敗，中止同步：{db_summary.get('error')}")

    json_ok, json_msg = validate_player_clips_json(clips_json_path)
    if not json_ok:
        raise RuntimeError(f"本機 player-clips.json 驗證失敗，中止同步：{json_msg}")

    for label, src, dst in (
        ("pirates.db", db_path, drive_data_dir / "pirates.db"),
        ("player-clips.json", clips_json_path, drive_data_dir / "player-clips.json"),
    ):
        src_sha = compute_sha256(src)
        dst_sha = compute_sha256(dst) if dst.is_file() else None
        if src_sha == dst_sha:
            print(f"  - [UNCHANGED] {label}: {dst} (SHA-256={src_sha[:12]}...)", flush=True)
            continue
        atomic_copy_file(src, dst)
        copied_sha = compute_sha256(dst)
        if copied_sha != src_sha:
            raise RuntimeError(f"複製 {label} 至 Drive 後 SHA-256 不一致 ({copied_sha} != {src_sha})")
        print(
            f"  - [SYNCED] {label} -> {dst} ({dst.stat().st_size:,} bytes, SHA-256={copied_sha[:12]}...)",
            flush=True,
        )


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="本機一鍵全庫三軌重算、審核頁重建與 Drive 同步工具")
    parser.add_argument(
        "--mode",
        choices=["cache-only", "with-vlm"],
        default="cache-only",
        help="重算模式：cache-only (純快取重算，0 下載 0 API) | with-vlm (沿用 A/B 快取並補跑新盲區 VLM API)",
    )
    parser.add_argument("--since", type=str, default="2024-01-01", help="起始比賽日期 (YYYY-MM-DD)")
    parser.add_argument("--match-ids", type=str, default=None, help="僅重算指定 match_id 清單（逗號分隔）")
    parser.add_argument("--dry-run", action="store_true", help="僅預覽指令與目標場次統計，不寫入任何檔案")
    parser.add_argument("--skip-review-pages", action="store_true", help="略過重建 Gameday 審核網頁與報表")
    parser.add_argument("--sync-to-drive", action="store_true", help="完成後將最新 pirates.db 與 player-clips.json 同步至 Google Drive")
    parser.add_argument("--drive-data-dir", type=Path, default=DEFAULT_DRIVE_DATA_DIR, help="Google Drive data/ 路徑")
    parser.add_argument("--db", type=Path, default=Path(DEFAULT_DB_PATH), help="SQLite 資料庫路徑")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_CLIPS_OUTPUT_PATH), help="player-clips.json 輸出路徑")
    args = parser.parse_args(argv)

    db_path = args.db if args.db.is_absolute() else (ROOT / args.db)
    clips_json_path = args.output if args.output.is_absolute() else (ROOT / args.output)
    match_ids = _parse_match_ids(args.match_ids)
    python_exe = sys.executable

    stats = _count_target_matches(db_path, args.since, match_ids)
    before_totals = _load_audit_totals(DEFAULT_AUDIT_SUMMARY_PATH)

    pipeline_cmd = _build_pipeline_cmd(
        python_exe=python_exe,
        mode=args.mode,
        since_date=args.since,
        match_ids_raw=args.match_ids,
        db_path=db_path,
        json_output=clips_json_path,
    )
    export_json_cmd = [python_exe, "-u", "src/export_json.py", "--db", str(db_path)]
    review_cmd = [python_exe, "-u", "src/export_pbp_review.py", "--db", str(db_path)]
    if args.match_ids and args.match_ids.strip():
        review_cmd.extend(["--match-ids", args.match_ids.strip()])
    else:
        review_cmd.append("--all")

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_db_path = DEFAULT_BACKUP_DIR / f"pirates_backup_pre_realign_{ts}.db"
    report_dir = DEFAULT_BACKUP_DIR / f"full_realign_{ts}"

    print("=" * 70, flush=True)
    print(f"🏟️ 台中小海盜 本機全庫三軌重算計畫 (mode={args.mode}, since={args.since})", flush=True)
    print(f"  - 資料庫路徑：{db_path}", flush=True)
    print(
        f"  - 範圍統計：具 URL 場次={stats['matches_with_urls']} | "
        f"含逐打席={stats['matches_with_pbp']} | 現有片段={stats['existing_clips']}",
        flush=True,
    )
    print(f"  - 備份路徑：{backup_db_path}", flush=True)
    print(f"  - 對照報告目錄：{report_dir}", flush=True)
    if args.sync_to_drive:
        print(f"  - Drive 同步目標：{args.drive_data_dir}", flush=True)
    print("=" * 70, flush=True)

    if args.dry_run:
        print("[DRY-RUN] 預計依序執行以下指令：", flush=True)
        print("  1. 備份 DB ->", backup_db_path)
        print("  2.", " ".join(pipeline_cmd))
        print("  3.", " ".join(export_json_cmd))
        if not args.skip_review_pages:
            print("  4.", " ".join(review_cmd))
        print("  5. Before vs After 量化分析 ->", report_dir)
        if args.sync_to_drive:
            print("  6. 同步 pirates.db 與 player-clips.json ->", args.drive_data_dir)
        return 0

    total_t0 = time.perf_counter()

    # 1. 備份基準 DB
    DEFAULT_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(db_path, backup_db_path)
    print(f"\n✅ [1/6] 已建立基準備份：{backup_db_path} ({backup_db_path.stat().st_size:,} bytes)", flush=True)

    # 2. 全庫三軌重算 + 匯出 player-clips.json
    _run_subprocess(pipeline_cmd, "[2/6] 執行三軌時間軸重算與 player-clips.json 匯出")

    # 3. 同步主資料 JSON
    _run_subprocess(export_json_cmd, "[3/6] 同步更新 web/public/data/pirates.json")

    # 4. 重建全庫 Gameday 審核頁與總表
    if not args.skip_review_pages:
        _run_subprocess(review_cmd, "[4/6] 重建 Gameday 審核頁與全庫審核總表")
    else:
        print("\n⏭️ [4/6] 已依 --skip-review-pages 略過審核頁重建。", flush=True)

    # 5. Before vs After 全庫成效分析
    print(f"\n{'=' * 70}", flush=True)
    print("▶ [5/6] 產生 Before vs After 全庫量化對照報告", flush=True)
    print(f"{'=' * 70}", flush=True)
    analysis = analyze_databases(
        before_db=backup_db_path,
        after_db=db_path,
        data_dir=ROOT / "data",
        match_ids=match_ids,
    )
    report_dir.mkdir(parents=True, exist_ok=True)
    md_path = report_dir / "colab_realign_report.md"
    csv_path = report_dir / "colab_realign_diff.csv"
    md_path.write_text(render_markdown_report(analysis, top_n=40), encoding="utf-8")
    export_diff_csv(analysis["diff_rows"], csv_path)

    meta = analysis["meta"]
    tm = analysis["transition_matrix"]
    audit = analysis["audit"]
    overall_b = analysis["confidence_summary"]["overall"]["before"]
    overall_a = analysis["confidence_summary"]["overall"]["after"]
    vlm_overwrites = len(audit["protected_vlm_overwrites"])
    prot_downgrades = len(audit["protected_downgrades"])
    b_mono = len(audit["before_monotonicity_violations"])
    a_mono = len(audit["after_monotonicity_violations"])

    print(
        f"  - 片段數量: {meta['before_clip_count']} ({meta['before_match_count']} 場) "
        f"-> {meta['after_clip_count']} ({meta['after_match_count']} 場) | 異動={meta['changed_count']} "
        f"(新增={meta['added_count']}, 移除={meta['removed_count']})",
        flush=True,
    )
    print(
        f"  - 信心度分布: high {overall_b['high']} -> {overall_a['high']} | "
        f"medium {overall_b['medium']} -> {overall_a['medium']} | "
        f"low {overall_b['low']} -> {overall_a['low']}",
        flush=True,
    )
    print(
        f"  - 共同片段遷移: 升級={tm['upgraded_count']}, 持平={tm['unchanged_count']}, 降級={tm['downgraded_count']}",
        flush=True,
    )
    print(
        f"  - 安全審計: 保護錨點VLM覆寫={vlm_overwrites}, 保護錨點降級={prot_downgrades}, "
        f"打席倒置(>30s)={b_mono} -> {a_mono}",
        flush=True,
    )
    print(f"  - 對照報告: {md_path}", flush=True)
    print(f"  - 差異明細: {csv_path}", flush=True)

    if not args.skip_review_pages:
        after_totals = _load_audit_totals(DEFAULT_AUDIT_SUMMARY_PATH)
        _print_audit_comparison(before_totals, after_totals)

    # 6. 安全不變量閘門檢查後，再同步至 Google Drive
    if args.sync_to_drive:
        if vlm_overwrites > 0 or a_mono > b_mono:
            raise RuntimeError(
                f"安全審計未通過（保護錨點VLM覆寫={vlm_overwrites}, 打席倒置 {b_mono} -> {a_mono}），"
                "已阻止覆寫 Google Drive！請檢查對照報告與備份 DB。"
            )
        _sync_outputs_to_drive(
            db_path=db_path,
            clips_json_path=clips_json_path,
            drive_data_dir=args.drive_data_dir,
        )

    total_elapsed = time.perf_counter() - total_t0
    print(f"\n🎉 全庫批次重算完成！總耗時：{total_elapsed:.1f} 秒（{total_elapsed / 60:.2f} 分鐘）", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
