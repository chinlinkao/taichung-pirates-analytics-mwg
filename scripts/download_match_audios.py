"""本機批次下載比賽 YouTube 純音軌（.m4a 為主）供手動同步至 Google Drive / Colab 升級 (scripts/download_match_audios.py)。

設計重點：
1. 從唯讀 SQLite (data/pirates.db) 依 --all / --missing-transcript-only / --match-ids / --since / --video-ids 篩選並按 video_id 去重。
2. 透過 yt-dlp 下載純音軌（優先原生 m4a），不下載視訊軌以大幅節省容量與時間。
3. 先於本機系統暫存目錄下載並執行 ffprobe 純音軌驗收（具 audio stream + >100KB），通過後才原子寫入目標目錄，
   避免半套損壞檔或同步鎖檔。
4. 支援斷點續傳（既有有效音軌自動略過、異常檔自動重抓）、--dry-run 與 --verify-only 總體檢。
   預設輸出至 data/audios_export/，抓完後可手動同步至 Google Drive `pirates_baseball/audios/`。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.download_match_videos import (  # noqa: E402
    _check_disk_free_gb,
    _check_required_binaries,
    _open_readonly_db,
    _parse_csv_list,
    query_target_videos,
)
from src.clips_scorebug import _get_yt_cookies_args, find_cached_video  # noqa: E402

DEFAULT_DB_PATH = Path("data/pirates.db")
DEFAULT_TRANSCRIPT_DIR = Path("data/transcripts")
DEFAULT_OUTPUT_DIR = Path("data/audios_export")
MIN_CACHED_AUDIO_BYTES = 100 * 1024
AUDIO_CACHE_EXTS = (".m4a", ".opus", ".webm", ".mp3", ".aac", ".wav")
DEFAULT_FRAGMENTS = 4
DEFAULT_SLEEP_SEC = 2.5
DEFAULT_RETRIES = 2
_ESTIMATED_MB_PER_MIN_AUDIO = 0.95


def build_audio_format_selector() -> str:
    """組合純音軌 yt-dlp 格式選擇鏈（優先 m4a，不抓視訊軌）。"""
    return "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"


def _merge_covered_seconds(windows: list[Any]) -> int:
    intervals: list[tuple[int, int]] = []
    for w in windows:
        if isinstance(w, (list, tuple)) and len(w) >= 2:
            a, b = int(w[0]), int(w[1])
            if b > a:
                intervals.append((a, b))
    if not intervals:
        return 0
    intervals.sort()
    merged: list[list[int]] = [[intervals[0][0], intervals[0][1]]]
    for a, b in intervals[1:]:
        if a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return sum(b - a for a, b in merged)


def query_target_audios(
    db_path: Path,
    *,
    match_ids: Optional[list[int]] = None,
    since_date: Optional[str] = None,
    video_ids: Optional[list[str]] = None,
    fetch_all: bool = False,
    missing_transcript_only: bool = False,
    non_turbo_only: bool = False,
    target_model: str = "large-v3-turbo",
    pbp_only: bool = False,
    video_cache_dir: Optional[Path] = None,
    transcript_dir: Path = DEFAULT_TRANSCRIPT_DIR,
    min_coverage_ratio: float = 0.95,
) -> list[dict[str, Any]]:
    """從唯讀 SQLite 查詢待抓取純音軌清單，可選僅保留逐字稿缺口或非目標模型影片。"""
    effective_all = bool(
        fetch_all or ((missing_transcript_only or non_turbo_only) and not (match_ids or since_date or video_ids))
    )
    items = query_target_videos(
        db_path,
        match_ids=match_ids,
        since_date=since_date,
        video_ids=video_ids,
        fetch_all=effective_all,
    )
    if not items:
        return []

    conn = _open_readonly_db(db_path)
    try:
        sb_dur_map = {
            str(r["video_id"]): int(r["max_end"])
            for r in conn.execute(
                "SELECT video_id, MAX(end_sec) AS max_end FROM video_scorebug_segments GROUP BY video_id"
            ).fetchall()
            if r["max_end"] is not None
        }
        pbp_vids: Optional[set[str]] = None
        if pbp_only or non_turbo_only:
            has_events_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='match_events'"
            ).fetchone()
            if has_events_tbl:
                pbp_vids = {
                    str(r[0])
                    for r in conn.execute(
                        """
                        SELECT DISTINCT mv.video_id
                        FROM match_videos mv
                        INNER JOIN match_events me ON me.match_id = mv.match_id
                        WHERE mv.video_id IS NOT NULL AND mv.video_id != ''
                        """
                    ).fetchall()
                }
    finally:
        conn.close()

    out: list[dict[str, Any]] = []
    for it in items:
        vid = it["video_id"]
        if pbp_vids is not None and vid not in pbp_vids:
            continue
        if video_cache_dir is not None and find_cached_video(vid, cache_dir=video_cache_dir) is not None:
            continue
        dur = it.get("duration_sec") or sb_dur_map.get(vid) or 0
        t_path = Path(transcript_dir) / f"{vid}.json"
        covered_sec = 0
        transcript_model = ""
        if t_path.is_file():
            try:
                t_data = json.loads(t_path.read_text(encoding="utf-8"))
                covered_sec = _merge_covered_seconds(t_data.get("windows", []))
                transcript_model = str(t_data.get("model") or "").strip()
            except (OSError, json.JSONDecodeError):
                covered_sec = 0
                transcript_model = ""

        ratio = (covered_sec / dur) if dur > 0 else (1.0 if covered_sec > 0 else 0.0)
        missing_sec = max(0, int(dur) - int(covered_sec)) if dur > 0 else 0
        enriched = {
            **it,
            "duration_sec": int(dur) if dur > 0 else it.get("duration_sec"),
            "covered_sec": covered_sec,
            "missing_sec": missing_sec,
            "coverage_ratio": round(ratio, 3),
            "transcript_model": transcript_model,
        }
        if missing_transcript_only:
            if t_path.is_file() and dur > 0 and ratio >= min_coverage_ratio:
                continue
        if non_turbo_only:
            is_complete = (dur > 0 and (ratio >= min_coverage_ratio or missing_sec <= 30)) or (
                dur == 0 and covered_sec > 0
            )
            if t_path.is_file() and transcript_model == target_model and is_complete:
                continue
        out.append(enriched)
    return out


def verify_audio_file(
    audio_path: Path,
    min_bytes: int = MIN_CACHED_AUDIO_BYTES,
) -> dict[str, Any]:
    """以檔案大小與 ffprobe 驗證純音軌檔是否有效（具備 audio stream）。"""
    p = Path(audio_path)
    base_res: dict[str, Any] = {
        "valid": False,
        "reason": "",
        "path": str(p),
        "size_bytes": 0,
        "audio_codec": None,
        "duration_sec": None,
    }
    if not p.is_file():
        base_res["reason"] = "檔案不存在"
        return base_res

    try:
        size_bytes = int(p.stat().st_size)
    except OSError as exc:
        base_res["reason"] = f"無法讀取檔案大小 ({exc})"
        return base_res

    base_res["size_bytes"] = size_bytes
    if size_bytes <= min_bytes:
        base_res["reason"] = f"檔案過小 (<{min_bytes // 1024}KB，目前 {size_bytes:,} bytes)"
        return base_res

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,sample_rate,channels",
        "-show_entries",
        "format=duration,size",
        "-of",
        "json",
        str(p),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except FileNotFoundError:
        base_res["reason"] = "找不到 ffprobe 指令，請先安裝 ffmpeg/ffprobe"
        return base_res
    except Exception as exc:
        base_res["reason"] = f"ffprobe 執行失敗 ({exc})"
        return base_res

    if proc.returncode != 0:
        err_tail = (proc.stderr or "").strip().splitlines()[-1:] or ["未知錯誤"]
        base_res["reason"] = f"ffprobe 解析失敗 ({err_tail[0]})"
        return base_res

    try:
        info = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        base_res["reason"] = "ffprobe 回傳非合法 JSON"
        return base_res

    streams = info.get("streams") or []
    fmt = info.get("format") or {}
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    if not audio_streams:
        base_res["reason"] = "缺少音軌"
        return base_res

    a0 = audio_streams[0]
    raw_dur = fmt.get("duration")
    dur_val: Optional[float] = None
    if raw_dur is not None:
        try:
            dur_val = round(float(raw_dur), 1)
        except (TypeError, ValueError):
            dur_val = None

    base_res.update(
        {
            "valid": True,
            "reason": "OK",
            "audio_codec": a0.get("codec_name"),
            "duration_sec": dur_val,
        }
    )
    return base_res


def find_existing_audio_candidates(output_dir: Path, video_id: str) -> list[Path]:
    """依序尋找輸出目錄中同 video_id 的既有純音軌候選檔案。"""
    found: list[Path] = []
    for ext in AUDIO_CACHE_EXTS:
        cand = output_dir / f"{video_id}{ext}"
        if cand.is_file():
            found.append(cand)
    return found


def build_ytdlp_audio_command(
    video_id: str,
    out_template: Path,
    *,
    fragments: int = DEFAULT_FRAGMENTS,
    cookies_path: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
) -> list[str]:
    """組裝 yt-dlp 純音軌下載指令。"""
    cookies_args: list[str] = []
    if cookies_path and cookies_path.strip():
        cp = Path(cookies_path.strip())
        if not (cp.is_file() and cp.stat().st_size > 0):
            raise FileNotFoundError(f"指定的 cookies 檔案無效或為空白：{cp}")
        cookies_args = ["--cookies", str(cp)]
    elif cookies_from_browser and cookies_from_browser.strip():
        cookies_args = ["--cookies-from-browser", cookies_from_browser.strip()]
    else:
        cookies_args = _get_yt_cookies_args()

    url = f"https://www.youtube.com/watch?v={video_id}"
    return [
        sys.executable,
        "-m",
        "yt_dlp",
        "-f",
        build_audio_format_selector(),
        "--concurrent-fragments",
        str(max(1, int(fragments))),
        "--no-part",
        "--no-playlist",
        "--newline",
        *cookies_args,
        "-o",
        str(out_template),
        url,
    ]


def _locate_staged_audio(staging_dir: Path, video_id: str) -> Optional[Path]:
    """在暫存目錄尋找已下載的純音軌主檔案（優先 .m4a）。"""
    for ext in AUDIO_CACHE_EXTS:
        exact = staging_dir / f"{video_id}{ext}"
        if exact.is_file():
            return exact
    cands = sorted(
        (p for p in staging_dir.glob(f"{video_id}.*") if not p.name.endswith(".part")),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    return cands[0] if cands else None


def download_single_audio(
    video_id: str,
    output_dir: Path,
    *,
    fragments: int = DEFAULT_FRAGMENTS,
    retries: int = DEFAULT_RETRIES,
    cookies_path: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    staging_parent: Optional[Path] = None,
) -> dict[str, Any]:
    """下載單支影片純音軌至暫存槽，通過 ffprobe 驗收後原子寫入 output_dir（既有有效檔則略過）。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    for existing in find_existing_audio_candidates(output_dir, video_id):
        ver_exist = verify_audio_file(existing)
        if ver_exist["valid"]:
            return {"ok": True, "status": "skipped", "path": existing, "verify": ver_exist}
        existing.unlink(missing_ok=True)

    max_attempts = max(1, int(retries) + 1)
    last_error = "未知錯誤"

    for attempt in range(max_attempts):
        if attempt > 0:
            backoff_sec = 5 * (3 ** (attempt - 1))
            print(f"    -> [重試 {attempt}/{retries}] 等待 {backoff_sec}s 後重試 {video_id}...", flush=True)
            time.sleep(backoff_sec)

        with tempfile.TemporaryDirectory(prefix=f"pirates_aud_{video_id}_", dir=staging_parent) as td:
            staging_dir = Path(td)
            out_template = staging_dir / f"{video_id}.%(ext)s"
            cmd = build_ytdlp_audio_command(
                video_id,
                out_template,
                fragments=fragments,
                cookies_path=cookies_path,
                cookies_from_browser=cookies_from_browser,
            )
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True)
            except Exception as exc:
                last_error = f"yt-dlp 執行例外 ({exc})"
                continue

            if proc.returncode != 0:
                err_lines = [ln.strip() for ln in (proc.stderr or proc.stdout or "").splitlines() if ln.strip()]
                tail = err_lines[-1] if err_lines else f"exit={proc.returncode}"
                last_error = f"yt-dlp 下載失敗 ({tail})"
                continue

            staged_audio = _locate_staged_audio(staging_dir, video_id)
            if staged_audio is None:
                produced = [p.name for p in staging_dir.iterdir()]
                last_error = f"未產出音軌檔案 (暫存目錄內容: {produced})"
                continue

            ver = verify_audio_file(staged_audio)
            if not ver["valid"]:
                last_error = f"音軌驗收失敗：{ver['reason']}"
                continue

            ext = staged_audio.suffix.lower() or ".m4a"
            final_dst = output_dir / f"{video_id}{ext}"
            tmp_dst = output_dir / f"{video_id}.tmp{ext}"
            try:
                tmp_dst.unlink(missing_ok=True)
                shutil.copy2(staged_audio, tmp_dst)
                os.replace(tmp_dst, final_dst)
            except Exception as exc:
                last_error = f"寫入目標目錄失敗 ({exc})"
                tmp_dst.unlink(missing_ok=True)
                continue
            finally:
                tmp_dst.unlink(missing_ok=True)

            return {"ok": True, "status": "downloaded", "path": final_dst, "verify": ver}

    return {"ok": False, "status": "failed", "error": last_error}


def verify_existing_audios(
    output_dir: Path,
    target_video_ids: Optional[list[str]] = None,
) -> tuple[int, dict[str, Any]]:
    """稽核既有純音軌目錄是否皆具備有效音訊軌（支援 --verify-only）。"""
    if not output_dir.exists():
        print(f"❌ 找不到音軌目錄：{output_dir}", flush=True)
        return 1, {"total": 0, "valid": 0, "invalid": 0, "total_bytes": 0, "failures": []}

    files: list[Path] = []
    if target_video_ids:
        for vid in target_video_ids:
            cands = find_existing_audio_candidates(output_dir, vid)
            files.append(cands[0] if cands else (output_dir / f"{vid}.m4a"))
    else:
        for ext in AUDIO_CACHE_EXTS:
            files.extend(
                p for p in output_dir.glob(f"*{ext}") if ".tmp." not in p.name
            )
        files = sorted(set(files))

    if not files:
        print(f"ℹ️ 目錄中尚無音軌檔案：{output_dir}", flush=True)
        return 0, {"total": 0, "valid": 0, "invalid": 0, "total_bytes": 0, "failures": []}

    valid_cnt = 0
    total_bytes = 0
    failures: list[tuple[str, str]] = []
    print(f"正在以 ffprobe 驗證 {len(files)} 支純音軌 ({output_dir})...", flush=True)
    for idx, fp in enumerate(files, start=1):
        res = verify_audio_file(fp)
        total_bytes += int(res["size_bytes"])
        if res["valid"]:
            valid_cnt += 1
            mb = res["size_bytes"] / (1024 * 1024)
            print(
                f"  [{idx}/{len(files)}] ✅ {fp.name} ({mb:.1f} MB, a={res['audio_codec']}, dur={res['duration_sec']}s)",
                flush=True,
            )
        else:
            failures.append((fp.name, res["reason"]))
            print(f"  [{idx}/{len(files)}] ❌ {fp.name} -> {res['reason']}", flush=True)

    gb = total_bytes / (1024 ** 3)
    print("\n" + "=" * 60, flush=True)
    print(f"總體檢結果：共 {len(files)} 支 | ✅ 通過 {valid_cnt} 支 | ❌ 異常 {len(failures)} 支 | 總容量 {gb:.2f} GB", flush=True)
    return (0 if not failures else 1), {
        "total": len(files),
        "valid": valid_cnt,
        "invalid": len(failures),
        "total_bytes": total_bytes,
        "failures": failures,
    }


def _estimate_audio_size_mb(duration_sec: Optional[int]) -> float:
    mins = (duration_sec / 60.0) if (duration_sec and duration_sec > 0) else 75.0
    return mins * _ESTIMATED_MB_PER_MIN_AUDIO


def run_batch_audio_download(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    transcript_dir: Path = DEFAULT_TRANSCRIPT_DIR,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    match_ids: Optional[list[int]] = None,
    since_date: Optional[str] = None,
    video_ids: Optional[list[str]] = None,
    fetch_all: bool = False,
    missing_transcript_only: bool = False,
    non_turbo_only: bool = False,
    pbp_only: bool = False,
    video_cache_dir: Optional[Path] = None,
    limit: Optional[int] = None,
    fragments: int = DEFAULT_FRAGMENTS,
    sleep_sec: float = DEFAULT_SLEEP_SEC,
    retries: int = DEFAULT_RETRIES,
    cookies_path: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    dry_run: bool = False,
    verify_only: bool = False,
    staging_parent: Optional[Path] = None,
) -> int:
    """執行批次檢查、驗收或純音軌下載主流程。"""
    if verify_only:
        bin_err = _check_required_binaries(need_ffmpeg=False)
        if bin_err:
            print(f"❌ {bin_err}", flush=True)
            return 1
        target_ids: Optional[list[str]] = None
        if match_ids or since_date or video_ids or fetch_all or missing_transcript_only or non_turbo_only:
            items = query_target_audios(
                db_path,
                match_ids=match_ids,
                since_date=since_date,
                video_ids=video_ids,
                fetch_all=fetch_all,
                missing_transcript_only=missing_transcript_only,
                non_turbo_only=non_turbo_only,
                pbp_only=pbp_only,
                video_cache_dir=video_cache_dir,
                transcript_dir=transcript_dir,
            )
            target_ids = [it["video_id"] for it in items]
        code, _ = verify_existing_audios(output_dir, target_video_ids=target_ids)
        return code

    items = query_target_audios(
        db_path,
        match_ids=match_ids,
        since_date=since_date,
        video_ids=video_ids,
        fetch_all=fetch_all,
        missing_transcript_only=missing_transcript_only,
        non_turbo_only=non_turbo_only,
        pbp_only=pbp_only,
        video_cache_dir=video_cache_dir,
        transcript_dir=transcript_dir,
    )
    if not items:
        print("ℹ️ 查無符合條件的比賽音軌。", flush=True)
        return 0

    bin_err = _check_required_binaries(need_ffmpeg=False)
    if bin_err and not dry_run:
        print(f"❌ {bin_err}", flush=True)
        return 1

    print(f"目標輸出目錄：{output_dir} | 篩選音軌數：{len(items)}", flush=True)

    skipped: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    existing_valid_bytes = 0

    for it in items:
        vid = it["video_id"]
        cands = find_existing_audio_candidates(output_dir, vid)
        valid_ver: Optional[dict[str, Any]] = None
        bad_reason: Optional[str] = None
        for cand in cands:
            ver = verify_audio_file(cand)
            if ver["valid"]:
                valid_ver = ver
                break
            bad_reason = ver["reason"]
        if valid_ver is not None:
            existing_valid_bytes += int(valid_ver["size_bytes"])
            skipped.append({**it, "verify": valid_ver})
        elif bad_reason:
            pending.append({**it, "status": f"異常重下({bad_reason})"})
        else:
            pending.append({**it, "status": "待下載"})

    if limit is not None and limit >= 0:
        pending = pending[:limit]

    est_mb = sum(_estimate_audio_size_mb(it.get("duration_sec")) for it in pending)
    total_hours = sum((it.get("duration_sec") or 0) for it in pending) / 3600.0
    free_gb = _check_disk_free_gb(output_dir)

    if dry_run:
        print("\n=== Dry-Run 純音軌預覽清單（不會實際下載）===", flush=True)
        print(f"  - 已存在且通過驗證（將略過）：{len(skipped)} 支", flush=True)
        print(
            f"  - 待下載／重下：{len(pending)} 支（總片長約 {total_hours:.1f} 小時，預估容量約 {est_mb / 1024:.2f} GB）",
            flush=True,
        )
        if free_gb is not None:
            print(f"  - 目標磁碟可用空間：{free_gb:.2f} GB", flush=True)
        for idx, it in enumerate(pending, start=1):
            dur_min = f"{it['duration_sec'] // 60}m" if it.get("duration_sec") else "?m"
            cov_pct = int(round((it.get("coverage_ratio") or 0.0) * 100))
            print(
                f"  [{idx}/{len(pending)}] {it['video_id']} | {it['match_date_iso'] or '-'} | "
                f"match={it['match_ids_csv'] or '-'} | {dur_min} | 轉錄覆蓋={cov_pct}% | {it['status']} | {it['title'][:40]}",
                flush=True,
            )
        print(
            "\n💡 下載完成後，請將本目錄內的所有音軌檔手動同步至 Google Drive："
            "`MyDrive/pirates_baseball/audios/`（對應 Colab 的 `CLIPS_AUDIO_CACHE_DIR`）。",
            flush=True,
        )
        return 0

    if not pending:
        print(
            f"✅ 所有目標純音軌 ({len(skipped)} 支) 均已存在且通過驗證，總容量 {existing_valid_bytes / (1024 ** 3):.2f} GB。",
            flush=True,
        )
        return 0

    print(
        f"準備下載 {len(pending)} 支純音軌（略過 {len(skipped)} 支；約 {total_hours:.1f} 小時 / 預估 {est_mb / 1024:.2f} GB"
        + (f"；可用空間 {free_gb:.2f} GB" if free_gb is not None else "")
        + "）",
        flush=True,
    )

    downloaded_ok: list[dict[str, Any]] = []
    downloaded_bytes = 0
    failed: list[tuple[str, str]] = []

    for idx, it in enumerate(pending, start=1):
        vid = it["video_id"]
        print(
            f"\n[{idx}/{len(pending)}] 下載純音軌 {vid} ({it['match_date_iso'] or '-'} {it['title'][:45]})...",
            flush=True,
        )
        res = download_single_audio(
            vid,
            output_dir,
            fragments=fragments,
            retries=retries,
            cookies_path=cookies_path,
            cookies_from_browser=cookies_from_browser,
            staging_parent=staging_parent,
        )
        if res["ok"]:
            ver = res["verify"]
            downloaded_bytes += int(ver["size_bytes"])
            downloaded_ok.append({**it, "verify": ver})
            mb = ver["size_bytes"] / (1024 * 1024)
            print(
                f"  ✅ 完成並通過驗收：{Path(res['path']).name} ({mb:.1f} MB, a={ver['audio_codec']}, dur={ver['duration_sec']}s)",
                flush=True,
            )
            if idx < len(pending) and sleep_sec > 0:
                jitter = random.uniform(0.8, 1.3)
                time.sleep(sleep_sec * jitter)
        else:
            failed.append((vid, res["error"]))
            print(f"  ❌ 失敗：{vid} -> {res['error']}", flush=True)

    total_gb = (existing_valid_bytes + downloaded_bytes) / (1024 ** 3)
    print("\n" + "=" * 60, flush=True)
    print(
        f"批次純音軌下載結束：目標 {len(items)} 支 | 略過 {len(skipped)} 支 | "
        f"✅ 新下載 {len(downloaded_ok)} 支 | ❌ 失敗 {len(failed)} 支 | 總容量 {total_gb:.2f} GB",
        flush=True,
    )
    print(
        f"💡 請將 `{output_dir}` 內的檔案同步至 Google Drive `pirates_baseball/audios/`，即可於 Colab 直接啟用。",
        flush=True,
    )
    if failed:
        fail_ids = ",".join(vid for vid, _ in failed)
        print(f"重試失敗音軌指令：\n  .venv\\Scripts\\python.exe scripts/download_match_audios.py --video-ids {fail_ids}", flush=True)
        return 1
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="本機批次下載比賽 YouTube 純音軌（.m4a + ffprobe 驗收）供手動同步至 Google Drive / Colab"
    )
    parser.add_argument("--match-ids", type=str, help="指定賽程 match_id 清單（逗號分隔）")
    parser.add_argument("--since", type=str, help="僅處理此日期（YYYY-MM-DD）起之比賽音軌")
    parser.add_argument("--video-ids", type=str, help="指定 YouTube video_id 清單（逗號分隔）")
    parser.add_argument("--all", dest="fetch_all", action="store_true", help="抓取資料庫中全部已配對比賽純音軌（供全庫升級）")
    parser.add_argument(
        "--missing-transcript-only",
        action="store_true",
        help="僅抓取逐字稿覆蓋率尚未達 95%% 的比賽音軌（補齊缺口）",
    )
    parser.add_argument(
        "--non-turbo-only",
        action="store_true",
        help="僅抓取尚有逐打席紀錄且未以 large-v3-turbo 完整覆蓋之比賽音軌（C2 方案）",
    )
    parser.add_argument(
        "--pbp-only",
        action="store_true",
        help="僅篩選具備逐打席事件 (match_events) 之比賽音軌",
    )
    parser.add_argument(
        "--video-cache-dir",
        type=str,
        default=None,
        help="既有 MP4/MKV/WEBM 預載影片目錄（若已存在 >1MB 影片檔則略過不重複抓音軌）",
    )
    parser.add_argument("--limit", type=int, default=None, help="限制本次最多下載幾支待抓音軌")
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"純音軌輸出目錄（預設 {DEFAULT_OUTPUT_DIR}；可改指 Google Drive 同步目錄）",
    )
    parser.add_argument(
        "--transcript-dir",
        type=str,
        default=str(DEFAULT_TRANSCRIPT_DIR),
        help=f"逐字稿快取目錄（預設 {DEFAULT_TRANSCRIPT_DIR}）",
    )
    parser.add_argument("--fragments", type=int, default=DEFAULT_FRAGMENTS, help=f"yt-dlp 併發分片數（預設 {DEFAULT_FRAGMENTS}）")
    parser.add_argument("--sleep", type=float, default=DEFAULT_SLEEP_SEC, help=f"每支下載後間隔秒數（預設 {DEFAULT_SLEEP_SEC}）")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help=f"失敗自動重試次數（預設 {DEFAULT_RETRIES}）")
    parser.add_argument("--cookies", type=str, default=None, help="指定 Netscape cookies.txt 路徑（選用）")
    parser.add_argument("--cookies-from-browser", type=str, default=None, help="從本機瀏覽器讀取 Cookies（如 firefox）")
    parser.add_argument("--dry-run", action="store_true", help="僅預覽待下載清單與預估容量，不實際下載")
    parser.add_argument("--verify-only", action="store_true", help="僅以 ffprobe 驗證輸出目錄既有純音軌")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH), help=f"SQLite 資料庫路徑（預設 {DEFAULT_DB_PATH}）")
    args = parser.parse_args(argv)

    match_id_strs = _parse_csv_list(args.match_ids)
    match_ids = [int(x) for x in match_id_strs] if match_id_strs else None
    video_ids = _parse_csv_list(args.video_ids)

    if not (
        match_ids
        or args.since
        or video_ids
        or args.fetch_all
        or args.missing_transcript_only
        or args.non_turbo_only
        or args.verify_only
    ):
        parser.print_help()
        print("\n常用範例：")
        print("  1) 預覽全庫 179 支純音軌容量（供 Colab large-v3-turbo 全庫升級）：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_audios.py --all --dry-run")
        print("  2) 預覽逐字稿缺口音軌清單（僅補齊 68.1 小時缺口）：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_audios.py --missing-transcript-only --dry-run")
        print("  3) 預覽 C2 方案（排除已完整 large-v3-turbo 與 Drive 已有 MP4）：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_audios.py --non-turbo-only --video-cache-dir G:\\我的雲端硬碟\\pirates_baseball\\videos --dry-run")
        return 0

    return run_batch_audio_download(
        db_path=Path(args.db),
        transcript_dir=Path(args.transcript_dir),
        output_dir=Path(args.output_dir),
        match_ids=match_ids,
        since_date=args.since,
        video_ids=video_ids,
        fetch_all=args.fetch_all,
        missing_transcript_only=args.missing_transcript_only,
        non_turbo_only=args.non_turbo_only,
        pbp_only=args.pbp_only,
        video_cache_dir=Path(args.video_cache_dir) if args.video_cache_dir else None,
        limit=args.limit,
        fragments=args.fragments,
        sleep_sec=args.sleep,
        retries=args.retries,
        cookies_path=args.cookies,
        cookies_from_browser=args.cookies_from_browser,
        dry_run=args.dry_run,
        verify_only=args.verify_only,
    )


if __name__ == "__main__":
    raise SystemExit(main())
