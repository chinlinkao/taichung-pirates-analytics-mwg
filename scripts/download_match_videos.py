"""本機批次下載比賽 YouTube MP4（強制含視訊與音軌）至 Google Drive 預載目錄 (scripts/download_match_videos.py)。

設計重點：
1. 從唯讀 SQLite (data/pirates.db) 依 --match-ids / --since / --video-ids / --all 篩選並按 video_id 去重。
2. 透過 yt-dlp 強制下載同時具備視訊軌與音訊軌之 360p MP4（絕不回落至純影像檔）。
3. 先於本機系統暫存目錄下載並執行 ffprobe 雙軌驗收（視訊 + 音訊 + >1MB），通過後才原子寫入目標目錄，
   避免 Google Drive 桌面版同步鎖檔或殘留缺音軌損壞檔。
4. 支援斷點續傳（既有有效檔自動略過、既有缺音軌/損壞檔自動重下）、--dry-run 與 --verify-only 總體檢。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.clips_scorebug import MIN_CACHED_VIDEO_BYTES, _get_yt_cookies_args  # noqa: E402

DEFAULT_DB_PATH = Path("data/pirates.db")
DEFAULT_OUTPUT_DIR = Path(r"G:\我的雲端硬碟\pirates_baseball\videos")
DEFAULT_MAX_HEIGHT = 360
DEFAULT_FRAGMENTS = 4
DEFAULT_SLEEP_SEC = 3.0
DEFAULT_RETRIES = 2
_ESTIMATED_MB_PER_MIN_360P = 2.2


def build_format_selector(max_height: int = DEFAULT_MAX_HEIGHT) -> str:
    """組合強制包含視訊與音軌的 yt-dlp 格式選擇鏈（絕不回落至純視訊或純音訊）。"""
    h = max(144, int(max_height))
    return "/".join(
        [
            f"best[height<={h}][ext=mp4][vcodec!=none][acodec!=none]",
            f"bestvideo[height<={h}][vcodec^=avc1][ext=mp4]+bestaudio[ext=m4a]",
            f"bestvideo[height<={h}][ext=mp4]+bestaudio[ext=m4a]",
            f"bestvideo[height<={h}]+bestaudio",
            f"best[height<={h}][vcodec!=none][acodec!=none]",
            "best[vcodec!=none][acodec!=none]",
        ]
    )


def _open_readonly_db(db_path: Path) -> sqlite3.Connection:
    """以唯讀模式開啟 SQLite 資料庫並開啟外鍵約束。"""
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        raise FileNotFoundError(
            f"找不到資料庫檔案：{resolved}（請先執行：python scripts/state_store.py pull --assets db）"
        )
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def query_target_videos(
    db_path: Path,
    *,
    match_ids: Optional[list[int]] = None,
    since_date: Optional[str] = None,
    video_ids: Optional[list[str]] = None,
    fetch_all: bool = False,
) -> list[dict[str, Any]]:
    """從唯讀 SQLite 查詢待處理之比賽影片清單並依 video_id 去重。"""
    if not (match_ids or since_date or video_ids or fetch_all):
        return []

    conn = _open_readonly_db(db_path)
    try:
        where_parts: list[str] = []
        params: list[Any] = []
        if match_ids:
            placeholders = ",".join("?" for _ in match_ids)
            where_parts.append(f"mv.match_id IN ({placeholders})")
            params.extend(int(mid) for mid in match_ids)
        if since_date:
            where_parts.append("m.match_date_iso >= ?")
            params.append(since_date.strip())
        if video_ids:
            placeholders = ",".join("?" for _ in video_ids)
            where_parts.append(f"mv.video_id IN ({placeholders})")
            params.extend(v.strip() for v in video_ids if v.strip())

        where_sql = f"WHERE {' AND '.join(where_parts)}" if where_parts else ""
        rows = conn.execute(
            f"""
            SELECT
                mv.video_id,
                MAX(COALESCE(m.match_date_iso, '')) AS match_date_iso,
                GROUP_CONCAT(DISTINCT m.id) AS match_ids_csv,
                COALESCE(yv.title, '') AS title,
                yv.duration_sec AS duration_sec
            FROM match_videos mv
            JOIN matches m ON m.id = mv.match_id
            LEFT JOIN youtube_videos yv ON yv.video_id = mv.video_id
            {where_sql}
            GROUP BY mv.video_id
            ORDER BY match_date_iso DESC, mv.video_id ASC
            """,
            tuple(params),
        ).fetchall()

        results: list[dict[str, Any]] = [
            {
                "video_id": str(r["video_id"]),
                "match_date_iso": str(r["match_date_iso"] or ""),
                "match_ids_csv": str(r["match_ids_csv"] or ""),
                "title": str(r["title"] or ""),
                "duration_sec": int(r["duration_sec"]) if r["duration_sec"] is not None else None,
            }
            for r in rows
        ]

        # 若使用者透過 --video-ids 指定了尚未配對場次的 video_id，補查 youtube_videos 或保留供單支下載
        if video_ids:
            found_ids = {item["video_id"] for item in results}
            missing_ids: list[str] = []
            seen_missing: set[str] = set()
            for raw_vid in video_ids:
                vid = raw_vid.strip()
                if vid and vid not in found_ids and vid not in seen_missing:
                    missing_ids.append(vid)
                    seen_missing.add(vid)

            if missing_ids:
                placeholders = ",".join("?" for _ in missing_ids)
                yv_rows = conn.execute(
                    f"""
                    SELECT video_id, COALESCE(title, '') AS title, duration_sec,
                           COALESCE(broadcast_date_iso, '') AS broadcast_date_iso
                    FROM youtube_videos
                    WHERE video_id IN ({placeholders})
                    """,
                    tuple(missing_ids),
                ).fetchall()
                yv_map = {str(r["video_id"]): dict(r) for r in yv_rows}
                for vid in missing_ids:
                    meta = yv_map.get(vid, {})
                    dur = meta.get("duration_sec")
                    results.append(
                        {
                            "video_id": vid,
                            "match_date_iso": str(meta.get("broadcast_date_iso") or ""),
                            "match_ids_csv": "",
                            "title": str(meta.get("title") or ""),
                            "duration_sec": int(dur) if dur is not None else None,
                        }
                    )
        return results
    finally:
        conn.close()


def verify_video_file(
    video_path: Path,
    min_bytes: int = MIN_CACHED_VIDEO_BYTES,
) -> dict[str, Any]:
    """以檔案大小與 ffprobe 驗證影片是否同時具備視訊軌與音訊軌。"""
    p = Path(video_path)
    base_res: dict[str, Any] = {
        "valid": False,
        "reason": "",
        "path": str(p),
        "size_bytes": 0,
        "video_codec": None,
        "audio_codec": None,
        "width": None,
        "height": None,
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
        base_res["reason"] = f"檔案過小 (<1MB，目前 {size_bytes:,} bytes)"
        return base_res

    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-show_entries",
        "stream=codec_type,codec_name,width,height",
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
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]

    if not video_streams:
        base_res["reason"] = "缺少視訊軌"
        return base_res
    if not audio_streams:
        base_res["reason"] = "缺少音軌"
        return base_res

    v0 = video_streams[0]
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
            "video_codec": v0.get("codec_name"),
            "audio_codec": a0.get("codec_name"),
            "width": v0.get("width"),
            "height": v0.get("height"),
            "duration_sec": dur_val,
        }
    )
    return base_res


def build_ytdlp_command(
    video_id: str,
    out_template: Path,
    *,
    max_height: int = DEFAULT_MAX_HEIGHT,
    fragments: int = DEFAULT_FRAGMENTS,
    cookies_path: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
) -> list[str]:
    """組裝 yt-dlp 下載指令（強制輸出含視訊與音軌之 mp4 容器）。"""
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
        build_format_selector(max_height),
        "--merge-output-format",
        "mp4",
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


def _locate_staged_mp4(staging_dir: Path, video_id: str) -> Optional[Path]:
    """在暫存下載目錄尋找對應之 .mp4 主檔案。"""
    exact = staging_dir / f"{video_id}.mp4"
    if exact.is_file():
        return exact
    mp4s = sorted(staging_dir.glob(f"{video_id}*.mp4"), key=lambda p: p.stat().st_size, reverse=True)
    return mp4s[0] if mp4s else None


def download_single_video(
    video_id: str,
    output_dir: Path,
    *,
    max_height: int = DEFAULT_MAX_HEIGHT,
    fragments: int = DEFAULT_FRAGMENTS,
    retries: int = DEFAULT_RETRIES,
    cookies_path: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    staging_parent: Optional[Path] = None,
) -> dict[str, Any]:
    """下載單支影片至本機暫存槽，通過 ffprobe 雙軌驗收後才原子寫入 output_dir。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    final_dst = output_dir / f"{video_id}.mp4"
    tmp_dst = output_dir / f"{video_id}.tmp.mp4"
    max_attempts = max(1, int(retries) + 1)
    last_error = "未知錯誤"

    for attempt in range(max_attempts):
        if attempt > 0:
            backoff_sec = 5 * (3 ** (attempt - 1))
            print(f"    -> [重試 {attempt}/{retries}] 等待 {backoff_sec}s 後重試 {video_id}...", flush=True)
            time.sleep(backoff_sec)

        with tempfile.TemporaryDirectory(prefix=f"pirates_dl_{video_id}_", dir=staging_parent) as td:
            staging_dir = Path(td)
            out_template = staging_dir / f"{video_id}.%(ext)s"
            cmd = build_ytdlp_command(
                video_id,
                out_template,
                max_height=max_height,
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

            staged_mp4 = _locate_staged_mp4(staging_dir, video_id)
            if staged_mp4 is None:
                produced = [p.name for p in staging_dir.iterdir()]
                last_error = f"未產出 .mp4 檔案 (暫存目錄內容: {produced})"
                continue

            ver = verify_video_file(staged_mp4)
            if not ver["valid"]:
                last_error = f"影片驗收失敗：{ver['reason']}"
                continue

            try:
                tmp_dst.unlink(missing_ok=True)
                shutil.copy2(staged_mp4, tmp_dst)
                os.replace(tmp_dst, final_dst)
            except Exception as exc:
                last_error = f"寫入目標目錄失敗 ({exc})"
                tmp_dst.unlink(missing_ok=True)
                continue
            finally:
                tmp_dst.unlink(missing_ok=True)

            return {"ok": True, "path": final_dst, "verify": ver}

    return {"ok": False, "error": last_error}


def verify_existing_videos(
    output_dir: Path,
    target_video_ids: Optional[list[str]] = None,
) -> tuple[int, dict[str, Any]]:
    """稽核既有影片目錄是否皆具備有效視訊與音軌（支援 --verify-only）。"""
    if not output_dir.exists():
        print(f"❌ 找不到影片目錄：{output_dir}", flush=True)
        return 1, {"total": 0, "valid": 0, "invalid": 0, "total_bytes": 0, "failures": []}

    files: list[Path]
    if target_video_ids:
        files = [output_dir / f"{vid}.mp4" for vid in target_video_ids]
    else:
        files = sorted(
            p for p in output_dir.glob("*.mp4") if not p.name.endswith(".tmp.mp4")
        )

    if not files:
        print(f"ℹ️ 目錄中尚無 .mp4 檔案：{output_dir}", flush=True)
        return 0, {"total": 0, "valid": 0, "invalid": 0, "total_bytes": 0, "failures": []}

    valid_cnt = 0
    total_bytes = 0
    failures: list[tuple[str, str]] = []
    print(f"正在以 ffprobe 驗證 {len(files)} 支影片 ({output_dir})...", flush=True)
    for idx, fp in enumerate(files, start=1):
        res = verify_video_file(fp)
        total_bytes += int(res["size_bytes"])
        if res["valid"]:
            valid_cnt += 1
            mb = res["size_bytes"] / (1024 * 1024)
            print(
                f"  [{idx}/{len(files)}] ✅ {fp.name} ({mb:.1f} MB, {res['width']}x{res['height']}, "
                f"v={res['video_codec']}, a={res['audio_codec']})",
                flush=True,
            )
        else:
            failures.append((fp.name, res["reason"]))
            print(f"  [{idx}/{len(files)}] ❌ {fp.name} -> {res['reason']}", flush=True)

    gb = total_bytes / (1024 ** 3)
    print("\n" + "=" * 60, flush=True)
    print(f"總體檢結果：共 {len(files)} 支 | ✅ 通過 {valid_cnt} 支 | ❌ 異常 {len(failures)} 支 | 總容量 {gb:.2f} GB", flush=True)
    if failures:
        print("異常清單：", flush=True)
        for name, reason in failures:
            print(f"  - {name}: {reason}", flush=True)
    return (0 if not failures else 1), {
        "total": len(files),
        "valid": valid_cnt,
        "invalid": len(failures),
        "total_bytes": total_bytes,
        "failures": failures,
    }


def _estimate_size_mb(duration_sec: Optional[int], max_height: int) -> float:
    """依片長與畫質估算檔案大小 (MB)。"""
    mins = (duration_sec / 60.0) if (duration_sec and duration_sec > 0) else 75.0
    scale = (max(144, int(max_height)) / 360.0) ** 1.5
    return mins * _ESTIMATED_MB_PER_MIN_360P * scale


def _check_required_binaries(*, need_ffmpeg: bool) -> Optional[str]:
    if not shutil.which("ffprobe"):
        return "找不到 ffprobe，請先確認已安裝 FFmpeg 並加入 PATH。"
    if need_ffmpeg and not shutil.which("ffmpeg"):
        return "找不到 ffmpeg，無法合併高畫質影音串流，請先確認已安裝 FFmpeg。"
    return None


def _check_disk_free_gb(target_dir: Path) -> Optional[float]:
    probe = target_dir
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        usage = shutil.disk_usage(probe)
        return usage.free / (1024 ** 3)
    except OSError:
        return None


def run_batch_download(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    match_ids: Optional[list[int]] = None,
    since_date: Optional[str] = None,
    video_ids: Optional[list[str]] = None,
    fetch_all: bool = False,
    limit: Optional[int] = None,
    max_height: int = DEFAULT_MAX_HEIGHT,
    fragments: int = DEFAULT_FRAGMENTS,
    sleep_sec: float = DEFAULT_SLEEP_SEC,
    retries: int = DEFAULT_RETRIES,
    cookies_path: Optional[str] = None,
    cookies_from_browser: Optional[str] = None,
    dry_run: bool = False,
    verify_only: bool = False,
    staging_parent: Optional[Path] = None,
) -> int:
    """執行批次檢查、驗收或下載主流程。"""
    if verify_only:
        bin_err = _check_required_binaries(need_ffmpeg=False)
        if bin_err:
            print(f"❌ {bin_err}", flush=True)
            return 1
        target_ids: Optional[list[str]] = None
        if match_ids or since_date or video_ids or fetch_all:
            items = query_target_videos(
                db_path,
                match_ids=match_ids,
                since_date=since_date,
                video_ids=video_ids,
                fetch_all=fetch_all,
            )
            target_ids = [it["video_id"] for it in items]
        code, _ = verify_existing_videos(output_dir, target_video_ids=target_ids)
        return code

    items = query_target_videos(
        db_path,
        match_ids=match_ids,
        since_date=since_date,
        video_ids=video_ids,
        fetch_all=fetch_all,
    )
    if not items:
        print("ℹ️ 查無符合條件的比賽影片。", flush=True)
        return 0

    bin_err = _check_required_binaries(need_ffmpeg=not dry_run)
    if bin_err:
        print(f"❌ {bin_err}", flush=True)
        return 1

    print(f"目標輸出目錄：{output_dir} | 畫質上限：{max_height}p | 篩選影片數：{len(items)}", flush=True)

    skipped: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    existing_valid_bytes = 0

    for it in items:
        vid = it["video_id"]
        dst = output_dir / f"{vid}.mp4"
        if dst.exists():
            ver = verify_video_file(dst)
            if ver["valid"]:
                existing_valid_bytes += int(ver["size_bytes"])
                skipped.append({**it, "verify": ver})
                continue
            print(f"  [重下警告] 既有檔案異常 ({dst.name}: {ver['reason']})，已排入重新下載", flush=True)
            pending.append({**it, "status": f"異常重下({ver['reason']})"})
        else:
            pending.append({**it, "status": "待下載"})

    if limit is not None and limit >= 0:
        pending = pending[:limit]

    est_mb = sum(_estimate_size_mb(it.get("duration_sec"), max_height) for it in pending)
    free_gb = _check_disk_free_gb(output_dir)

    if dry_run:
        print("\n=== Dry-Run 預覽清單（不會實際下載）===", flush=True)
        print(f"  - 已通過雙軌驗證（將略過）：{len(skipped)} 支", flush=True)
        print(f"  - 待下載／重下：{len(pending)} 支（預估約 {est_mb / 1024:.2f} GB）", flush=True)
        if free_gb is not None:
            print(f"  - 目標磁碟可用空間：{free_gb:.2f} GB", flush=True)
        for idx, it in enumerate(pending, start=1):
            dur_min = f"{it['duration_sec'] // 60}m" if it.get("duration_sec") else "?m"
            print(
                f"  [{idx}/{len(pending)}] {it['video_id']} | {it['match_date_iso'] or '-'} | "
                f"match={it['match_ids_csv'] or '-'} | {dur_min} | {it['status']} | {it['title'][:45]}",
                flush=True,
            )
        return 0

    if not pending:
        print(
            f"✅ 所有目標影片 ({len(skipped)} 支) 均已存在且通過視訊+音軌驗證，總容量 {existing_valid_bytes / (1024 ** 3):.2f} GB。",
            flush=True,
        )
        return 0

    print(
        f"準備下載 {len(pending)} 支影片（略過既有有效 {len(skipped)} 支；預估需約 {est_mb / 1024:.2f} GB"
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
            f"\n[{idx}/{len(pending)}] 下載 {vid} ({it['match_date_iso'] or '-'} {it['title'][:45]})...",
            flush=True,
        )
        res = download_single_video(
            vid,
            output_dir,
            max_height=max_height,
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
                f"  ✅ 完成並通過驗收：{vid}.mp4 ({mb:.1f} MB, {ver['width']}x{ver['height']}, "
                f"v={ver['video_codec']}, a={ver['audio_codec']})",
                flush=True,
            )
            if idx < len(pending) and sleep_sec > 0:
                time.sleep(sleep_sec)
        else:
            failed.append((vid, res["error"]))
            print(f"  ❌ 失敗：{vid} -> {res['error']}", flush=True)

    total_gb = (existing_valid_bytes + downloaded_bytes) / (1024 ** 3)
    print("\n" + "=" * 60, flush=True)
    print(
        f"批次下載結束：目標 {len(items)} 支 | 略過 {len(skipped)} 支 | "
        f"✅ 新下載 {len(downloaded_ok)} 支 | ❌ 失敗 {len(failed)} 支 | 有效總容量 {total_gb:.2f} GB",
        flush=True,
    )
    if failed:
        fail_ids = ",".join(vid for vid, _ in failed)
        print("失敗明細：", flush=True)
        for vid, err in failed:
            print(f"  - {vid}: {err}", flush=True)
        print(f"重試失敗影片指令：\n  .venv\\Scripts\\python.exe scripts/download_match_videos.py --video-ids {fail_ids}", flush=True)
        return 1
    return 0


def _parse_csv_list(raw: Optional[str]) -> Optional[list[str]]:
    if not raw:
        return None
    items = [x.strip() for x in raw.split(",") if x.strip()]
    return items or None


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="本機批次下載比賽 YouTube MP4（含視訊+音軌 ffprobe 驗收）至 Google Drive 預載目錄"
    )
    parser.add_argument("--match-ids", type=str, help="指定賽程 match_id 清單（逗號分隔，如 2353,2354,2468）")
    parser.add_argument("--since", type=str, help="僅處理此日期（YYYY-MM-DD）起之比賽影片")
    parser.add_argument("--video-ids", type=str, help="指定 YouTube video_id 清單（逗號分隔）")
    parser.add_argument("--all", dest="fetch_all", action="store_true", help="處理資料庫中全部已配對比賽影片")
    parser.add_argument("--limit", type=int, default=None, help="限制本次最多下載幾支待抓影片（方便分批搬運）")
    parser.add_argument(
        "--output-dir",
        type=str,
        default=str(DEFAULT_OUTPUT_DIR),
        help=f"MP4 輸出目錄（預設 {DEFAULT_OUTPUT_DIR}）",
    )
    parser.add_argument(
        "--max-height",
        type=int,
        default=DEFAULT_MAX_HEIGHT,
        help=f"畫質高度上限（預設 {DEFAULT_MAX_HEIGHT}p）",
    )
    parser.add_argument(
        "--fragments",
        type=int,
        default=DEFAULT_FRAGMENTS,
        help=f"yt-dlp 併發分片數（預設 {DEFAULT_FRAGMENTS}）",
    )
    parser.add_argument(
        "--sleep",
        type=float,
        default=DEFAULT_SLEEP_SEC,
        help=f"每支成功下載後休眠秒數（預設 {DEFAULT_SLEEP_SEC}）",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        help=f"單支失敗自動重試次數（預設 {DEFAULT_RETRIES}）",
    )
    parser.add_argument("--cookies", type=str, default=None, help="指定 Netscape cookies.txt 路徑（選用）")
    parser.add_argument(
        "--cookies-from-browser",
        type=str,
        default=None,
        help="從本機瀏覽器讀取 YouTube Cookies，如 firefox（選用）",
    )
    parser.add_argument("--dry-run", action="store_true", help="僅列出待下載清單與預估容量，不實際下載")
    parser.add_argument("--verify-only", action="store_true", help="僅以 ffprobe 驗證輸出目錄既有 MP4 是否皆含視訊與音軌")
    parser.add_argument("--db", type=str, default=str(DEFAULT_DB_PATH), help=f"SQLite 資料庫路徑（預設 {DEFAULT_DB_PATH}）")
    args = parser.parse_args(argv)

    match_id_strs = _parse_csv_list(args.match_ids)
    match_ids = [int(x) for x in match_id_strs] if match_id_strs else None
    video_ids = _parse_csv_list(args.video_ids)

    if not (match_ids or args.since or video_ids or args.fetch_all or args.verify_only):
        parser.print_help()
        print("\n常用範例：")
        print("  1) 預覽 3 場冒煙測試清單（不下載）：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_videos.py --match-ids 2353,2354,2468 --dry-run")
        print("  2) 下載 3 場冒煙測試至 Google Drive 預載資料夾：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_videos.py --match-ids 2353,2354,2468")
        print("  3) 下載 2026-11-01 以來比賽影片：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_videos.py --since 2026-11-01")
        print("  4) 驗證目錄內既有 MP4 是否皆含視訊與音軌：")
        print("     .venv\\Scripts\\python.exe scripts/download_match_videos.py --verify-only")
        return 0

    return run_batch_download(
        db_path=Path(args.db),
        output_dir=Path(args.output_dir),
        match_ids=match_ids,
        since_date=args.since,
        video_ids=video_ids,
        fetch_all=args.fetch_all,
        limit=args.limit,
        max_height=args.max_height,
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
