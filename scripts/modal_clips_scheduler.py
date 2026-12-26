"""Modal Serverless GPU 每日雲端排程與隨選執行腳本 (scripts/modal_clips_scheduler.py)。

兩階段極致省費架構：
1. 階段一（CPU 守門函式 `dispatch_daily_clips_sync`，每日台灣時間 09:50 執行）：
   - 僅耗費 cpu=1.0（數秒結束），透過 rclone lsjson 列出 Google Drive `yt_daily_job/cloud_sync_upload`
     與 `pirates_baseball/data/{video_timelines,transcripts}` 檔名清單（0 MB 影片下載），
     搭配 origin/main 最新 `data/pipeline_state.json` 拉取之 `data/pirates.db` 判斷是否有新片或剛補齊官網文字之場次。
   - 若無任何待處理工作，直接結束不啟動 GPU（接近 $0 成本）。
2. 階段二（按需 GPU Worker `run_gpu_clips_worker`，配置 L4 GPU + Modal Volume `/vol`）：
   - 僅拉取本次真正需要的 Muse MP4 至本機暫存，並增量同步 Drive 快取至 `/vol/drive_mirror/data`。
   - 呼叫 `scripts/cloud_clips_update.py` 執行最新版三軌 GPU 辨識、無文字預熱快取、GameDay 網頁產出、
     `src/verify.py` 驗證、SQLite WAL 收斂與推送 origin/main（自動觸發 GitHub Pages 部署）。
   - 無論成功或失敗，皆於 finally 使用 `rclone copy --update` 回寫快取與日誌至 Drive（嚴禁使用 sync/delete）。
"""

from __future__ import annotations

import base64
import binascii
import ctypes
import glob
import json
import os
import re
import shutil
import site
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional, Sequence
from urllib.parse import quote

try:
    import modal
except ImportError:  # 允許未安裝 modal 套件的本機測試環境正常匯入純邏輯函式
    modal = None  # type: ignore[assignment]

APP_NAME = "pirates-clips-cloud-scheduler"
VOLUME_NAME = "pirates-clips-cache"
VOLUME_MOUNT_PATH = "/vol"
SECRET_NAME = "pirates-cloud-secrets"
REPO_URL = "https://github.com/chinlinkao/taichung-pirates-analytics-mwg.git"
REPO_BRANCH = "main"

SCHEDULE_CRON = "50 9 * * *"
SCHEDULE_TIMEZONE = "Asia/Taipei"
DEFAULT_GPU = "L4"
ONNXRUNTIME_GPU_SPEC = "onnxruntime-gpu==1.22.0"

DEFAULT_RCLONE_REMOTE = "gdrive"
DEFAULT_MUSE_REMOTE_PATH = "yt_daily_job/cloud_sync_upload"
DEFAULT_DRIVE_PROJECT_PATH = "pirates_baseball"
DEFAULT_SINCE_DATE = "2026-11-01"

DRIVE_CACHE_SUBDIRS: tuple[str, ...] = (
    "raw_html",
    "transcripts",
    "video_timelines",
    "scorebug_cache",
    "vlm_cache",
)

VIDEO_MEDIA_EXTS: tuple[str, ...] = (".mp4", ".mkv", ".webm")
MIN_VIDEO_BYTES: int = 1_048_576
_IGNORED_MEDIA_SUFFIXES: tuple[str, ...] = (".part", ".ytdl")

_EXACT_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MUSE_DATED_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_([A-Za-z0-9_-]{11})$")
_BRACKET_YT_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
_RCLONE_SECTION_RE = re.compile(r"^\s*\[[^\]]+\]\s*$", re.MULTILINE)


def sanitize_secret_text(text: str, secrets: Sequence[str] = ()) -> str:
    """遮罩字串中任何非空機密權杖（含 URL-encoded 形式），防止外洩至日誌。"""
    masked = text
    for raw in secrets:
        token = (raw or "").strip()
        if not token:
            continue
        masked = masked.replace(token, "***REDACTED***")
        encoded = quote(token, safe="")
        if encoded and encoded != token:
            masked = masked.replace(encoded, "***REDACTED***")
    return masked


def decode_base64_secret_file(b64_text: str, dest_path: Path, *, label: str = "secret") -> Path:
    """安全驗證並解碼 Base64 密鑰寫入暫存檔（0o600），錯誤訊息絕不洩漏原文。"""
    cleaned = "".join((b64_text or "").split())
    if not cleaned:
        raise ValueError(f"{label} 為空，請確認 Modal Secret 設定。")
    try:
        raw_bytes = base64.b64decode(cleaned.encode("ascii"), validate=True)
    except (ValueError, binascii.Error, UnicodeEncodeError) as exc:
        raise ValueError(f"{label} 不是有效的 Base64 格式。") from exc
    if not raw_bytes.strip():
        raise ValueError(f"{label} 解碼後內容為空。")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    dest_path.write_bytes(raw_bytes)
    try:
        os.chmod(dest_path, 0o600)
    except OSError:
        pass
    return dest_path


def decode_rclone_config(b64_text: str, work_dir: Path) -> Path:
    """將 RCLONE_CONFIG_B64 解碼至獨立工作目錄中的 rclone.conf，並驗證含有效區段標頭。"""
    conf_path = decode_base64_secret_file(b64_text, Path(work_dir) / "rclone.conf", label="RCLONE_CONFIG_B64")
    content = conf_path.read_text(encoding="utf-8", errors="replace")
    if not _RCLONE_SECTION_RE.search(content):
        conf_path.unlink(missing_ok=True)
        raise ValueError("RCLONE_CONFIG_B64 解碼後缺少 [remote] 設定區段，請重新匯出 rclone.conf。")
    return conf_path


def extract_video_id_from_media_name(
    filename: str,
    size_bytes: int,
    known_video_ids: Optional[set[str]] = None,
) -> Optional[str]:
    """從遠端檔名與大小解析 video_id（過濾 .tmp.*、.part 與 <= 1MB 小檔）。"""
    p = Path(filename)
    name_lower = p.name.lower()
    if p.suffix.lower() not in VIDEO_MEDIA_EXTS:
        return None
    if ".tmp." in name_lower or name_lower.endswith(_IGNORED_MEDIA_SUFFIXES):
        return None
    if int(size_bytes or 0) <= MIN_VIDEO_BYTES:
        return None

    stem = p.stem
    if known_video_ids:
        for vid in sorted(known_video_ids, key=len, reverse=True):
            if not vid:
                continue
            if stem == vid:
                return vid
            if re.search(rf"(?:^|[_\-\s\[\(]){re.escape(vid)}(?:$|[_\-\s\]\)])", stem):
                return vid

    if _EXACT_YT_ID_RE.match(stem):
        return stem
    m_dated = _MUSE_DATED_ID_RE.match(stem)
    if m_dated:
        return m_dated.group(1)
    m_bracket = _BRACKET_YT_ID_RE.search(stem)
    if m_bracket:
        return m_bracket.group(1)
    return None


def parse_rclone_lsjson_videos(
    lsjson_raw: str,
    known_video_ids: Optional[set[str]] = None,
) -> dict[str, dict[str, Any]]:
    """解析 `rclone lsjson -R --files-only` 輸出，建立 video_id -> 遠端檔案資訊映射。"""
    text = (lsjson_raw or "").strip()
    if not text:
        return {}
    entries = json.loads(text)
    if not isinstance(entries, list):
        raise ValueError("rclone lsjson 輸出格式非 JSON 陣列")

    videos: dict[str, dict[str, Any]] = {}
    sorted_entries = sorted(
        (e for e in entries if isinstance(e, dict)),
        key=lambda e: str(e.get("Path") or e.get("Name") or ""),
    )
    for item in sorted_entries:
        if item.get("IsDir"):
            continue
        rel_path = str(item.get("Path") or item.get("Name") or "").replace("\\", "/").lstrip("/")
        name = str(item.get("Name") or Path(rel_path).name)
        size = int(item.get("Size") or 0)
        vid = extract_video_id_from_media_name(name, size, known_video_ids=known_video_ids)
        if not vid or vid in videos:
            continue
        videos[vid] = {
            "video_id": vid,
            "path": rel_path,
            "name": name,
            "size": size,
        }
    return videos


def parse_rclone_lsjson_stem_set(lsjson_raw: str, suffix: str = ".json") -> set[str]:
    """解析 Drive 快取目錄（video_timelines / transcripts）的 lsjson，取得既有快取 video_id 集合。"""
    text = (lsjson_raw or "").strip()
    if not text:
        return set()
    entries = json.loads(text)
    if not isinstance(entries, list):
        return set()
    stems: set[str] = set()
    sfx = suffix.lower()
    for item in entries:
        if not isinstance(item, dict) or item.get("IsDir"):
            continue
        name = str(item.get("Name") or item.get("Path") or "").strip()
        size = int(item.get("Size") or 0)
        if name.lower().endswith(sfx) and size > 10:
            stems.add(Path(name).stem)
    return stems


def build_rclone_lsjson_cmd(
    rclone_conf: Path,
    remote_spec: str,
    *,
    recursive: bool = True,
) -> list[str]:
    """組裝唯讀列出 Google Drive 檔案資訊的 rclone lsjson 指令。"""
    cmd = [
        "rclone",
        "lsjson",
        "--config",
        str(rclone_conf),
        "--files-only",
    ]
    if recursive:
        cmd.append("-R")
    cmd.append(remote_spec)
    return cmd


def build_rclone_copy_cmd(
    rclone_conf: Path,
    src: str,
    dst: str,
    *,
    include_patterns: Sequence[str] = (),
    transfers: int = 4,
    retries: int = 3,
) -> list[str]:
    """組裝安全增量複製 rclone copy 指令（強制 --update，嚴禁 sync / purge / delete）。"""
    cmd = [
        "rclone",
        "copy",
        "--config",
        str(rclone_conf),
        "--update",
        "--fast-list",
        "--checkers",
        "16",
        "--transfers",
        str(transfers),
        "--retries",
        str(retries),
        "--low-level-retries",
        "5",
    ]
    for pat in include_patterns:
        norm_pat = "/" + str(pat).replace("\\", "/").lstrip("/")
        cmd.extend(["--include", norm_pat])
    cmd.extend([src, dst])
    return cmd


def collect_nvidia_lib_dirs() -> list[str]:
    """掃描 site-packages 內 nvidia/*/lib 目錄供注入 LD_LIBRARY_PATH。"""
    dirs: list[str] = []
    candidates = list(site.getsitepackages())
    user_sp = site.getusersitepackages()
    if user_sp:
        candidates.append(user_sp)
    for sp in candidates:
        dirs.extend(glob.glob(os.path.join(sp, "nvidia", "*", "lib")))
    return [p for p in dict.fromkeys(dirs) if os.path.isdir(p)]


def inject_cuda12_env(env: dict[str, str]) -> dict[str, str]:
    """將 CUDA 12 nvidia 函式庫目錄注入環境變數，避免 onnxruntime-gpu 靜默退回 CPU。"""
    nvidia_libs = collect_nvidia_lib_dirs()
    if not nvidia_libs:
        return env
    cur_ld = env.get("LD_LIBRARY_PATH", "")
    env["LD_LIBRARY_PATH"] = ":".join(nvidia_libs + ([cur_ld] if cur_ld else []))
    for lib_dir in nvidia_libs:
        for so_name in ("libcublasLt.so.12", "libcublas.so.12", "libcudnn_ops.so.9", "libcudnn.so.9"):
            so_path = os.path.join(lib_dir, so_name)
            if os.path.isfile(so_path):
                try:
                    ctypes.CDLL(so_path, mode=ctypes.RTLD_GLOBAL)
                except OSError:
                    pass
    return env


def _load_known_video_ids_ro(db_path: Path) -> set[str]:
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        return set()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    known: set[str] = set()
    try:
        for table in ("match_videos", "youtube_videos"):
            try:
                rows = conn.execute(f"SELECT DISTINCT video_id FROM {table};").fetchall()
            except sqlite3.OperationalError:
                continue
            for r in rows:
                vid = str(r[0] or "").strip()
                if vid:
                    known.add(vid)
    finally:
        conn.close()
    return known


def plan_modal_dispatch_work(
    *,
    db_path: Path,
    muse_remote_videos: dict[str, dict[str, Any]],
    cached_timeline_vids: set[str],
    cached_transcript_vids: set[str],
    since_date: str = DEFAULT_SINCE_DATE,
    precache_unpublished: bool = True,
    force_realign: bool = False,
    force_gpu: bool = False,
    manifest_eligible_vids: Optional[set[str]] = None,
) -> dict[str, Any]:
    """比對 Muse 遠端影片、Drive 快取與最新 pirates.db，決定是否須啟動 GPU 或免 GPU CPU 路徑與精準下載清單。"""
    mf_vids = manifest_eligible_vids or set()
    if not muse_remote_videos and not force_gpu:
        return {
            "should_launch_gpu": False,
            "should_run_cpu_align": False,
            "reason": "Muse 上傳目錄目前無有效比賽影片，略過 GPU 啟動。",
            "muse_video_count": 0,
            "gpu_needed_video_ids": [],
            "align_needed_match_ids": [],
            "align_needed_video_ids": [],
            "manifest_fast_track_video_ids": [],
            "unpublished_precached_video_ids": [],
            "already_done_video_ids": [],
            "files_to_download": [],
        }

    resolved_db = Path(db_path).resolve()
    if not resolved_db.is_file():
        raise FileNotFoundError(f"找不到資料庫檔案進行排程判斷：{resolved_db}")

    conn = sqlite3.connect(f"{resolved_db.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    try:
        clips_match_ids = {
            int(r[0])
            for r in conn.execute("SELECT DISTINCT match_id FROM player_video_clips;").fetchall()
        }
        bindings_by_vid: dict[str, list[dict[str, Any]]] = {}
        if muse_remote_videos:
            ph = ",".join("?" for _ in muse_remote_videos)
            rows = conn.execute(
                f"""
                SELECT mv.video_id, m.id AS match_id, m.match_date_iso, m.boxscore_url, m.pbp_url
                FROM match_videos mv
                JOIN matches m ON m.id = mv.match_id
                WHERE mv.video_id IN ({ph})
                ORDER BY m.match_date_iso ASC, m.id ASC
                """,
                tuple(sorted(muse_remote_videos.keys())),
            ).fetchall()
            for r in rows:
                vid = str(r["video_id"])
                bindings_by_vid.setdefault(vid, []).append(
                    {
                        "match_id": int(r["match_id"]),
                        "match_date_iso": str(r["match_date_iso"] or ""),
                        "playable": bool(r["boxscore_url"] and r["pbp_url"]),
                    }
                )
    finally:
        conn.close()

    gpu_needed_video_ids: list[str] = []
    align_needed_match_ids: list[int] = []
    align_needed_video_ids: list[str] = []
    manifest_fast_track_video_ids: list[str] = []
    unpublished_precached_video_ids: list[str] = []
    already_done_video_ids: list[str] = []

    for vid in sorted(muse_remote_videos.keys()):
        is_manifest_eligible = vid in mf_vids
        has_both_caches = (vid in cached_timeline_vids) and (vid in cached_transcript_vids)
        bound_matches = bindings_by_vid.get(vid, [])
        playable_in_scope = [
            m for m in bound_matches
            if m["playable"] and (not m["match_date_iso"] or m["match_date_iso"] >= since_date)
        ]
        only_older_matches = bool(bound_matches) and all(
            m["match_date_iso"] and m["match_date_iso"] < since_date for m in bound_matches
        )

        if playable_in_scope:
            missing_clips_mids = [
                m["match_id"] for m in playable_in_scope
                if force_realign or m["match_id"] not in clips_match_ids
            ]
            if is_manifest_eligible:
                # 具合格 Manifest 之影片絕不列入 gpu_needed_video_ids 與 MP4 下載清單
                if missing_clips_mids:
                    manifest_fast_track_video_ids.append(vid)
                    align_needed_video_ids.append(vid)
                    for mid in missing_clips_mids:
                        if mid not in align_needed_match_ids:
                            align_needed_match_ids.append(mid)
                else:
                    already_done_video_ids.append(vid)
            else:
                if not has_both_caches:
                    gpu_needed_video_ids.append(vid)
                if missing_clips_mids or not has_both_caches:
                    align_needed_video_ids.append(vid)
                    for mid in missing_clips_mids or [m["match_id"] for m in playable_in_scope]:
                        if mid not in align_needed_match_ids:
                            align_needed_match_ids.append(mid)
                else:
                    already_done_video_ids.append(vid)
        elif only_older_matches:
            already_done_video_ids.append(vid)
        else:
            # 未綁定 DB 或官網尚無 Boxscore/PBP 文字紀錄
            if is_manifest_eligible:
                unpublished_precached_video_ids.append(vid)
            elif not has_both_caches and precache_unpublished:
                gpu_needed_video_ids.append(vid)
            else:
                unpublished_precached_video_ids.append(vid)

    # 僅下載非 Manifest 豁免且需要 GPU / 傳統對齊之 MP4
    gpu_target_vids = (
        set(muse_remote_videos.keys())
        if force_gpu
        else (set(gpu_needed_video_ids) | (set(align_needed_video_ids) - mf_vids))
    )
    files_to_download = [muse_remote_videos[v]["path"] for v in sorted(gpu_target_vids) if v in muse_remote_videos]

    should_run_cpu_align = bool(
        not force_gpu
        and not gpu_needed_video_ids
        and align_needed_match_ids
        and all(v in mf_vids for v in align_needed_video_ids)
    )
    should_launch = bool(
        force_gpu
        or gpu_needed_video_ids
        or (align_needed_match_ids and not should_run_cpu_align)
    )
    if force_gpu:
        reason = "已設定 force_gpu=True，強制啟動 GPU Worker。"
    elif should_run_cpu_align:
        reason = (
            f"偵測到 {len(align_needed_match_ids)} 場待對齊場次皆具合格 Manifest（{manifest_fast_track_video_ids}），"
            "走免 GPU 輕量 CPU 快速通道。"
        )
    elif gpu_needed_video_ids or align_needed_match_ids:
        reason = (
            f"偵測到待處理任務：需 GPU 補快取/預熱 {len(gpu_needed_video_ids)} 支，"
            f"待對齊入庫 {len(align_needed_match_ids)} 場（{len(align_needed_video_ids)} 支）。"
        )
    else:
        reason = (
            f"所有 Muse 影片均已完成快取與對齊（已入庫 {len(already_done_video_ids)} 支，"
            f"已預熱待官網文字 {len(unpublished_precached_video_ids)} 支），今日略過 GPU 啟動。"
        )

    return {
        "should_launch_gpu": should_launch,
        "should_run_cpu_align": should_run_cpu_align,
        "reason": reason,
        "muse_video_count": len(muse_remote_videos),
        "gpu_needed_video_ids": gpu_needed_video_ids,
        "align_needed_match_ids": align_needed_match_ids,
        "align_needed_video_ids": align_needed_video_ids,
        "manifest_fast_track_video_ids": manifest_fast_track_video_ids,
        "unpublished_precached_video_ids": unpublished_precached_video_ids,
        "already_done_video_ids": already_done_video_ids,
        "files_to_download": files_to_download,
    }


def _run_cmd(
    cmd: Sequence[str],
    *,
    cwd: Optional[Path] = None,
    env: Optional[dict[str, str]] = None,
    secrets: Sequence[str] = (),
    stream: bool = False,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    run_env["PYTHONUTF8"] = "1"
    run_env["PYTHONIOENCODING"] = "utf-8"
    run_env["PYTHONUNBUFFERED"] = "1"
    if env:
        run_env.update(env)

    if not stream:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd) if cwd else None,
            env=run_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        safe_out = sanitize_secret_text(proc.stdout or "", secrets)
        safe_err = sanitize_secret_text(proc.stderr or "", secrets)
        res = subprocess.CompletedProcess(list(cmd), proc.returncode, safe_out, safe_err)
        if check and res.returncode != 0:
            raise RuntimeError(f"指令執行失敗 (exit={res.returncode}): {' '.join(cmd)}\n{safe_err or safe_out}")
        return res

    proc = subprocess.Popen(
        list(cmd),
        cwd=str(cwd) if cwd else None,
        env=run_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
    )
    assert proc.stdout is not None
    lines: list[str] = []
    for line in proc.stdout:
        safe_line = sanitize_secret_text(line, secrets)
        lines.append(safe_line)
        print(safe_line, end="", flush=True)
    rc = proc.wait()
    res = subprocess.CompletedProcess(list(cmd), rc, "".join(lines), "")
    if check and rc != 0:
        raise RuntimeError(f"指令執行失敗 (exit={rc}): {' '.join(cmd)}")
    return res


def _rclone_lsjson_optional(
    rclone_conf: Path,
    remote_spec: str,
    *,
    secrets: Sequence[str] = (),
) -> str:
    """呼叫 rclone lsjson；若遠端目錄尚未建立（exit code 3）則回傳空陣列。"""
    cmd = build_rclone_lsjson_cmd(rclone_conf, remote_spec, recursive=True)
    res = _run_cmd(cmd, secrets=secrets, check=False)
    if res.returncode == 0:
        return res.stdout
    if res.returncode == 3:
        return "[]"
    raise RuntimeError(f"rclone lsjson 失敗 ({remote_spec}, exit={res.returncode}): {res.stderr.strip()}")


def execute_dispatcher_job(
    *,
    since_date: str = DEFAULT_SINCE_DATE,
    precache_unpublished: bool = True,
    force_realign: bool = False,
    force_gpu: bool = False,
    run_data_sync_first: bool = False,
    rclone_remote: Optional[str] = None,
    muse_remote_path: Optional[str] = None,
    drive_project_path: Optional[str] = None,
) -> dict[str, Any]:
    """階段一 CPU 守門主體：不下載影片、不開 GPU，僅比對遠端清單與最新 DB 決定是否喚醒 GPU。"""
    rclone_b64 = os.environ.get("RCLONE_CONFIG_B64", "")
    remote_name = (rclone_remote or os.environ.get("RCLONE_REMOTE_NAME") or DEFAULT_RCLONE_REMOTE).strip()
    muse_path = (muse_remote_path or os.environ.get("MUSE_DRIVE_REMOTE_PATH") or DEFAULT_MUSE_REMOTE_PATH).strip().strip("/")
    drive_proj = (drive_project_path or os.environ.get("DRIVE_PROJECT_REMOTE_PATH") or DEFAULT_DRIVE_PROJECT_PATH).strip().strip("/")
    secrets = [
        rclone_b64,
        os.environ.get("GITHUB_PAT", ""),
        os.environ.get("GEMINI_API_KEY", ""),
        os.environ.get("YT_COOKIES_B64", ""),
    ]

    work_dir = Path(tempfile.mkdtemp(prefix="modal_dispatch_"))
    try:
        rclone_conf = decode_rclone_config(rclone_b64, work_dir)
        repo_dir = work_dir / "repo"
        print(f"[Dispatcher] 正在檢出 {REPO_BRANCH} 最新資料庫...", flush=True)
        _run_cmd(
            ["git", "clone", "--depth", "1", "--branch", REPO_BRANCH, REPO_URL, str(repo_dir)],
            secrets=secrets,
        )
        _run_cmd(
            [sys.executable, "-u", "scripts/state_store.py", "--repo-root", str(repo_dir), "pull", "--assets", "db"],
            cwd=repo_dir,
            secrets=secrets,
        )
        db_path = repo_dir / "data" / "pirates.db"
        known_vids = _load_known_video_ids_ro(db_path)

        muse_raw = _rclone_lsjson_optional(rclone_conf, f"{remote_name}:{muse_path}", secrets=secrets)
        tl_raw = _rclone_lsjson_optional(rclone_conf, f"{remote_name}:{drive_proj}/data/video_timelines", secrets=secrets)
        tr_raw = _rclone_lsjson_optional(rclone_conf, f"{remote_name}:{drive_proj}/data/transcripts", secrets=secrets)

        muse_videos = parse_rclone_lsjson_videos(muse_raw, known_video_ids=known_vids)
        tl_stems = parse_rclone_lsjson_stem_set(tl_raw)
        tr_stems = parse_rclone_lsjson_stem_set(tr_raw)
        manifest_dir = repo_dir / "data" / "gemini_manifests"
        manifest_eligible_vids = {
            p.stem
            for p in manifest_dir.glob("*.json")
            if p.name != "manifest_index.json" and not p.name.startswith(".") and ".tmp" not in p.name
        } if manifest_dir.is_dir() else set()

        plan = plan_modal_dispatch_work(
            db_path=db_path,
            muse_remote_videos=muse_videos,
            cached_timeline_vids=tl_stems,
            cached_transcript_vids=tr_stems,
            since_date=since_date,
            precache_unpublished=precache_unpublished,
            force_realign=force_realign,
            force_gpu=force_gpu,
            manifest_eligible_vids=manifest_eligible_vids,
        )
        if run_data_sync_first and not plan["should_launch_gpu"]:
            plan["should_launch_gpu"] = True
            plan["reason"] = "已啟用 run_data_sync_first=True，強制啟動 GPU Worker 先行同步官網賽果。"
        print(f"[Dispatcher] 判斷結果：{plan['reason']}", flush=True)
        print(f"[Dispatcher] 精準下載清單 ({len(plan['files_to_download'])} 支): {plan['files_to_download']}", flush=True)
        return plan
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


def execute_gpu_clips_job(
    *,
    since_date: str = DEFAULT_SINCE_DATE,
    files_to_download: Sequence[str] = (),
    precache_unpublished: bool = True,
    run_data_sync_first: bool = False,
    force_realign: bool = False,
    auto_git_push: bool = True,
    dry_run: bool = False,
    require_gpu_provider: bool = True,
    volume_root: Path = Path(VOLUME_MOUNT_PATH),
    rclone_remote: Optional[str] = None,
    muse_remote_path: Optional[str] = None,
    drive_project_path: Optional[str] = None,
    volume_commit_fn: Optional[Callable[[], None]] = None,
) -> dict[str, Any]:
    """階段二 GPU Worker 主體：同步快取與指定 MP4 → 呼叫 cloud_clips_update.py → finally 回寫 Drive。"""
    rclone_b64 = os.environ.get("RCLONE_CONFIG_B64", "")
    yt_cookies_b64 = os.environ.get("YT_COOKIES_B64", "")
    remote_name = (rclone_remote or os.environ.get("RCLONE_REMOTE_NAME") or DEFAULT_RCLONE_REMOTE).strip()
    muse_path = (muse_remote_path or os.environ.get("MUSE_DRIVE_REMOTE_PATH") or DEFAULT_MUSE_REMOTE_PATH).strip().strip("/")
    drive_proj = (drive_project_path or os.environ.get("DRIVE_PROJECT_REMOTE_PATH") or DEFAULT_DRIVE_PROJECT_PATH).strip().strip("/")
    secrets = [
        rclone_b64,
        yt_cookies_b64,
        os.environ.get("GITHUB_PAT", ""),
        os.environ.get("GEMINI_API_KEY", ""),
    ]

    work_root = Path(tempfile.mkdtemp(prefix="modal_gpu_job_"))
    rclone_dir = work_root / "rclone_secret"
    ws_dir = work_root / "workspace"
    muse_local_dir = work_root / "muse_upload"
    logs_dir = work_root / "modal_logs"
    tmp_clips_media = work_root / "tmp_clips_media"

    drive_mirror_root = Path(volume_root) / "drive_mirror"
    drive_data_dir = drive_mirror_root / "data"
    drive_audios_dir = drive_mirror_root / "audios"
    drive_videos_dir = drive_mirror_root / "videos"
    hf_cache_dir = Path(volume_root) / "hf_cache"

    for d in (muse_local_dir, logs_dir, tmp_clips_media, drive_data_dir, drive_audios_dir, drive_videos_dir, hf_cache_dir):
        d.mkdir(parents=True, exist_ok=True)

    rclone_conf: Optional[Path] = None
    run_status = "failed"
    log_path = logs_dir / f"modal_update_{datetime.now().strftime('%Y%m%d_%H%M%S')}.log"

    try:
        rclone_conf = decode_rclone_config(rclone_b64, rclone_dir)

        # 1. 增量拉取 Drive 快取至持久化 Modal Volume（嚴禁 sync）
        print("[GPU Worker 1/4] 正在增量同步 Google Drive 快取至 Modal Volume...", flush=True)
        for sub in DRIVE_CACHE_SUBDIRS:
            local_sub = drive_data_dir / sub
            local_sub.mkdir(parents=True, exist_ok=True)
            _run_cmd(
                build_rclone_copy_cmd(rclone_conf, f"{remote_name}:{drive_proj}/data/{sub}", str(local_sub)),
                secrets=secrets,
                check=False,
            )
        _run_cmd(
            build_rclone_copy_cmd(rclone_conf, f"{remote_name}:{drive_proj}/audios", str(drive_audios_dir)),
            secrets=secrets,
            check=False,
        )

        # 2. 僅下載本次需要的 Muse MP4（或全部若 files_to_download 未指定）
        print(f"[GPU Worker 2/4] 正在下載待處理 Muse 影片（指定 {len(files_to_download)} 支）...", flush=True)
        if files_to_download:
            _run_cmd(
                build_rclone_copy_cmd(
                    rclone_conf,
                    f"{remote_name}:{muse_path}",
                    str(muse_local_dir),
                    include_patterns=files_to_download,
                ),
                secrets=secrets,
                stream=True,
            )
        else:
            _run_cmd(
                build_rclone_copy_cmd(rclone_conf, f"{remote_name}:{muse_path}", str(muse_local_dir)),
                secrets=secrets,
                stream=True,
            )

        # 3. Clone 完整 Git 歷史至本機暫存區
        print("[GPU Worker 3/4] 正在檢出完整 Git 工作區...", flush=True)
        _run_cmd(
            ["git", "clone", "-b", REPO_BRANCH, REPO_URL, str(ws_dir)],
            secrets=secrets,
            stream=True,
        )
        _run_cmd(
            [sys.executable, "-u", "scripts/state_store.py", "--repo-root", str(ws_dir), "pull", "--assets", "db,durations"],
            cwd=ws_dir,
            secrets=secrets,
            stream=True,
        )

        # 4. 設定 GPU 最佳環境變數並呼叫既有 scripts/cloud_clips_update.py
        sub_env = os.environ.copy()
        sub_env.update(
            {
                "WHISPER_MODEL": "large-v3-turbo",
                "WHISPER_DEVICE": "cuda",
                "WHISPER_COMPUTE_TYPE": "float16",
                "WHISPER_USE_BATCHED": "0",
                "WHISPER_BATCH_SIZE": "16",
                "GEMINI_VLM_MODEL": sub_env.get("GEMINI_VLM_MODEL", "gemini-3.8-flash"),
                "GEMINI_STRONG_VLM_MODEL": sub_env.get("GEMINI_STRONG_VLM_MODEL", "gemini-4-hydrogen"),
                "HF_HOME": str(hf_cache_dir),
                "CLIPS_VIDEO_CACHE_DIR": str(drive_videos_dir),
                "CLIPS_AUDIO_CACHE_DIR": str(drive_audios_dir),
                "CLIPS_TMP_MEDIA_DIR": str(tmp_clips_media),
            }
        )
        inject_cuda12_env(sub_env)

        if yt_cookies_b64.strip():
            ck_path = decode_base64_secret_file(yt_cookies_b64, rclone_dir / "cookies.txt", label="YT_COOKIES_B64")
            sub_env["YT_COOKIES_PATH"] = str(ck_path)

        cmd = [
            sys.executable,
            "-u",
            "scripts/cloud_clips_update.py",
            "--repo-root",
            str(ws_dir),
            "--drive-data-dir",
            str(drive_data_dir),
            "--muse-upload-dir",
            str(muse_local_dir),
            "--extra-video-dir",
            str(drive_videos_dir),
            "--muse-scope-mode",
            "muse_only",
            "--muse-archive-mode",
            "keep",
            "--since",
            since_date,
            "--asr-mode",
            "voice_first",
            "--vlm-mode",
            "blind_only",
            "--log-file",
            str(log_path),
        ]
        cmd.append("--precache-unpublished" if precache_unpublished else "--no-precache-unpublished")
        if require_gpu_provider and not dry_run:
            cmd.append("--require-gpu-provider")
        if run_data_sync_first:
            cmd.append("--run-data-sync-first")
        if force_realign:
            cmd.append("--force-realign")
        cmd.append("--auto-git-push" if auto_git_push else "--no-git-push")
        if dry_run:
            cmd.append("--dry-run")

        print("[GPU Worker 4/4] 正在執行 scripts/cloud_clips_update.py...", flush=True)
        _run_cmd(cmd, cwd=ws_dir, env=sub_env, secrets=secrets, stream=True)
        run_status = "succeeded"
        return {
            "status": run_status,
            "log_file": str(log_path.name),
            "downloaded_files": list(files_to_download),
        }
    finally:
        # 即使任務異常，仍強制回寫已產出的 Drive 快取、備份與日誌（嚴禁 sync）
        if rclone_conf is not None and rclone_conf.is_file():
            print("[GPU Worker Cleanup] 正在增量回寫快取、備份與執行日誌至 Google Drive...", flush=True)
            for sub in DRIVE_CACHE_SUBDIRS:
                local_sub = drive_data_dir / sub
                if local_sub.is_dir():
                    _run_cmd(
                        build_rclone_copy_cmd(rclone_conf, str(local_sub), f"{remote_name}:{drive_proj}/data/{sub}"),
                        secrets=secrets,
                        check=False,
                    )
            for backup_name in ("pirates.db", "player-clips.json"):
                backup_src = drive_data_dir / backup_name
                if backup_src.is_file():
                    _run_cmd(
                        build_rclone_copy_cmd(
                            rclone_conf,
                            str(drive_data_dir),
                            f"{remote_name}:{drive_proj}/data",
                            include_patterns=[backup_name],
                        ),
                        secrets=secrets,
                        check=False,
                    )
            if logs_dir.is_dir() and any(logs_dir.iterdir()):
                _run_cmd(
                    build_rclone_copy_cmd(rclone_conf, str(logs_dir), f"{remote_name}:{drive_proj}/logs"),
                    secrets=secrets,
                    check=False,
                )

        if volume_commit_fn is not None:
            try:
                volume_commit_fn()
            except Exception as exc:
                print(f"[WARN] Modal Volume commit 發生異常：{exc}", flush=True)

        shutil.rmtree(work_root, ignore_errors=True)


if modal is not None:
    app = modal.App(APP_NAME)
    cache_volume = modal.Volume.from_name(VOLUME_NAME, create_if_missing=True)
    cloud_secret = modal.Secret.from_name(SECRET_NAME)

    cpu_image = (
        modal.Image.debian_slim(python_version="3.11")
        .apt_install("git", "rclone", "ca-certificates")
        .pip_install("httpx", "beautifulsoup4", "lxml", "tenacity", "python-dotenv")
    )

    gpu_image = (
        modal.Image.debian_slim(python_version="3.11")
        .apt_install("ffmpeg", "git", "rclone", "ca-certificates", "libgl1", "libglib2.0-0")
        .pip_install(
            "faster-whisper",
            "rapidocr-onnxruntime",
            "google-genai",
            "pypinyin",
            "opencv-python-headless",
            "yt-dlp",
            "python-dotenv",
            "httpx",
            "beautifulsoup4",
            "lxml",
            "tenacity",
        )
        .run_commands("pip uninstall -y onnxruntime || true")
        .pip_install(
            ONNXRUNTIME_GPU_SPEC,
            "nvidia-cublas-cu12",
            "nvidia-cuda-nvrtc-cu12",
            "nvidia-cuda-runtime-cu12",
            "nvidia-cudnn-cu12",
            "nvidia-cufft-cu12",
            "nvidia-curand-cu12",
            "nvidia-cusolver-cu12",
            "nvidia-cusparse-cu12",
            "nvidia-nvjitlink-cu12",
        )
        .run_commands(
            'python -c "import glob, os, site; dirs = sorted({p for sp in site.getsitepackages() for p in glob.glob(os.path.join(sp, \'nvidia\', \'*\', \'lib\')) if os.path.isdir(p)}); open(\'/etc/ld.so.conf.d/nvidia-pip.conf\', \'w\').write(\'\\n\'.join(dirs) + \'\\n\')" && ldconfig && python -c "import onnxruntime as ort, os, subprocess, sys; so = os.path.join(os.path.dirname(ort.__file__), \'capi\', \'libonnxruntime_providers_cuda.so\'); out = subprocess.check_output([\'ldd\', so], text=True); missing = [l for l in out.splitlines() if \'not found\' in l and \'libcuda.so\' not in l]; print(\'ORT CUDA ldd missing:\', missing); sys.exit(1 if missing else 0)"'
        )
    )

    @app.function(
        image=gpu_image,
        gpu=DEFAULT_GPU,
        max_containers=1,
        timeout=5400,
        volumes={VOLUME_MOUNT_PATH: cache_volume},
        secrets=[cloud_secret],
    )
    def run_gpu_clips_worker(
        since_date: str = DEFAULT_SINCE_DATE,
        files_to_download: list[str] | None = None,
        precache_unpublished: bool = True,
        run_data_sync_first: bool = False,
        force_realign: bool = False,
        auto_git_push: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Modal L4 GPU Worker：掛載持久化 Volume 執行三軌管線並同步回 Drive 與 GitHub。"""
        return execute_gpu_clips_job(
            since_date=since_date,
            files_to_download=files_to_download or [],
            precache_unpublished=precache_unpublished,
            run_data_sync_first=run_data_sync_first,
            force_realign=force_realign,
            auto_git_push=auto_git_push,
            dry_run=dry_run,
            require_gpu_provider=True,
            volume_root=Path(VOLUME_MOUNT_PATH),
            volume_commit_fn=cache_volume.commit,
        )

    @app.function(
        image=cpu_image,
        cpu=1.0,
        max_containers=1,
        timeout=600,
        secrets=[cloud_secret],
        schedule=modal.Cron(SCHEDULE_CRON, timezone=SCHEDULE_TIMEZONE),
    )
    def dispatch_daily_clips_sync(
        since_date: str = DEFAULT_SINCE_DATE,
        precache_unpublished: bool = True,
        run_data_sync_first: bool = False,
        force_realign: bool = False,
        force_gpu: bool = False,
        auto_git_push: bool = True,
        dry_run: bool = False,
        auto_spawn: bool = True,
    ) -> dict[str, Any]:
        """每日台灣時間 09:50 CPU 守門排程：無待處理任務時立即結束；有任務時非同步 spawn GPU Worker。"""
        plan = execute_dispatcher_job(
            since_date=since_date,
            precache_unpublished=precache_unpublished,
            force_realign=force_realign,
            force_gpu=force_gpu,
            run_data_sync_first=run_data_sync_first,
        )
        if plan.get("should_run_cpu_align") and not dry_run:
            # 免 GPU 輕量 CPU 路徑：直接走 Track M (--manifest-mode only) 處理已具合格 Manifest 之場次
            work_dir = Path(tempfile.mkdtemp(prefix="modal_cpu_track_m_"))
            try:
                ws_dir = work_dir / "workspace"
                _run_cmd(["git", "clone", "-b", REPO_BRANCH, REPO_URL, str(ws_dir)], stream=True)
                _run_cmd(
                    [sys.executable, "-u", "scripts/state_store.py", "--repo-root", str(ws_dir), "pull", "--assets", "db,durations"],
                    cwd=ws_dir,
                    stream=True,
                )
                _run_cmd(
                    [
                        sys.executable,
                        "-u",
                        "scripts/cloud_clips_update.py",
                        "--repo-root",
                        str(ws_dir),
                        "--manifest-mode",
                        "only",
                        "--skip-yt-preflight",
                        "--no-precache-unpublished",
                        "--auto-git-push" if auto_git_push else "--no-git-push",
                    ],
                    cwd=ws_dir,
                    stream=True,
                )
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
            return {"dispatched": True, "cpu_fast_track": True, "plan": plan}

        if not plan["should_launch_gpu"]:
            return {"dispatched": False, "plan": plan}

        if dry_run:
            print("[Dispatcher] DRY-RUN 模式：偵測到待處理任務但未實際喚醒 GPU Worker。", flush=True)
            return {"dispatched": False, "dry_run_would_launch": True, "plan": plan}

        if not auto_spawn:
            return {"dispatched": False, "ready_for_gpu": True, "plan": plan}

        # 使用非同步 spawn() 解除 Dispatcher 600s 超時對 GPU Worker (5400s) 的限制
        call = run_gpu_clips_worker.spawn(
            since_date=since_date,
            files_to_download=plan["files_to_download"],
            precache_unpublished=precache_unpublished,
            run_data_sync_first=run_data_sync_first,
            force_realign=force_realign,
            auto_git_push=auto_git_push,
            dry_run=False,
        )
        print(f"[Dispatcher] 已非同步派發 GPU Worker (call_id={call.object_id})，守門函式即將退場。", flush=True)
        return {"dispatched": True, "spawned_call_id": call.object_id, "plan": plan}

    @app.local_entrypoint()
    def main(
        since: str = DEFAULT_SINCE_DATE,
        run_data_sync_first: bool = False,
        force_gpu: bool = False,
        force_realign: bool = False,
        auto_git_push: bool = True,
        dry_run: bool = False,
        precache_unpublished: bool = True,
    ) -> None:
        """提供 `modal run scripts/modal_clips_scheduler.py` 手動試跑或補跑進入點。"""
        dispatch_res = dispatch_daily_clips_sync.remote(
            since_date=since,
            precache_unpublished=precache_unpublished,
            run_data_sync_first=run_data_sync_first,
            force_realign=force_realign,
            force_gpu=force_gpu,
            auto_git_push=auto_git_push,
            dry_run=dry_run,
            auto_spawn=False,
        )
        plan = dispatch_res.get("plan", {})
        if not plan.get("should_launch_gpu") or dry_run:
            print(json.dumps(dispatch_res, ensure_ascii=False, indent=2), flush=True)
            return

        worker_res = run_gpu_clips_worker.remote(
            since_date=since,
            files_to_download=plan.get("files_to_download", []),
            precache_unpublished=precache_unpublished,
            run_data_sync_first=run_data_sync_first,
            force_realign=force_realign,
            auto_git_push=auto_git_push,
            dry_run=False,
        )
        print(json.dumps({"dispatched": True, "plan": plan, "worker": worker_res}, ensure_ascii=False, indent=2), flush=True)
