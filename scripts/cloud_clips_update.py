"""Colab + Google Drive 全雲端「更新影片片段與 GameDay 網頁」編排腳本 (scripts/cloud_clips_update.py)。

設計對齊 web/vite-plugin-local-clips.ts 的 5 步驟本機流程，並針對雲端環境補齊分層快取、Preflight 與 Git 安全推送：
1. Git 同步（git pull --rebase origin main），確保 /content/workspace/data/ 為真實 Git 目錄並取得每日最新 pirates.db。
   - 僅將 .gitignore 內大型快取子目錄（raw_html, transcripts, video_timelines, scorebug_cache, vlm_cache）軟連結至 Google Drive。
   - 選用前導步驟（--run-data-sync-first）：可於週末賽後搶先執行 run_pipeline.py --auto-current。
2. Preflight 媒體檢查 + 執行三軌影片定位管線 (src/clips_pipeline.py)。
3. 產出 GameDay 網頁與審核總表 (src/export_pbp_review.py --all)、同步靜態 JSON (export_clips_json.py + export_json.py)，
   並通過強制驗證閘道 (src/verify.py)。
4. 實質異動比對（正規化排除 meta.generated_at 與 clip id；若無實質異動則還原時間戳檔案並略過提交）。
5. 原子備份最新 pirates.db 與 player-clips.json 至 Google Drive，檢查遠端無二進位衝突後精準 git add / commit / push origin main。
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.export_yt_cookies import verify_cookies_file  # noqa: E402
from scripts.sync_colab_outputs import (  # noqa: E402
    atomic_copy_file,
    compute_sha256,
    inspect_db_summary,
    validate_player_clips_json,
)

DRIVE_CACHE_SUBDIRS: tuple[str, ...] = (
    "raw_html",
    "transcripts",
    "video_timelines",
    "scorebug_cache",
    "vlm_cache",
)

ALLOWED_ASR_MODES: tuple[str, ...] = (
    "voice_first",
    "targeted",
    "low_medium",
    "speech_pa",
    "full",
    "off",
)

ALLOWED_VLM_MODES: tuple[str, ...] = (
    "off",
    "blind_only",
    "upgrade_v3",
    "cv_only",
    "force",
)

# 嚴禁加上 [skip ci]，推送後才能自動觸發 .github/workflows/deploy-web.yml 部署線上看板
DEFAULT_COMMIT_MSG = "chore(clips): Colab 雲端更新球員影片片段與 GameDay 網頁"
DEFAULT_SYNC_AND_CLIPS_COMMIT_MSG = "chore(clips): Colab 雲端同步賽事、影片片段與 GameDay 網頁"

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONFLICT_CODES: frozenset[str] = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD"})


@dataclass
class CloudUpdateConfig:
    """雲端更新管線執行設定。"""

    repo_root: Path = ROOT
    drive_data_dir: Optional[Path] = None
    since: str = "2026-11-01"
    match_ids: Optional[str] = None
    video_id: Optional[str] = None
    asr_mode: str = "voice_first"
    model: Optional[str] = None
    vlm_mode: str = "blind_only"
    run_data_sync_first: bool = False
    discover: bool = False
    parse_only: bool = False
    align_only: bool = False
    force_realign: bool = False
    force_scorebug: bool = False
    force_asr: bool = False
    reset_vlm: bool = False
    auto_git_push: bool = True
    skip_git_pull: bool = False
    skip_yt_preflight: bool = False
    skip_verify: bool = False
    dry_run: bool = False
    remote: str = "origin"
    branch: str = "main"
    git_user_name: str = "colab-clips-bot"
    git_user_email: str = "colab-clips-bot@users.noreply.github.com"
    commit_message: Optional[str] = None
    github_token: Optional[str] = None
    python_exe: str = sys.executable


@dataclass
class CloudUpdateResult:
    """雲端更新管線執行結果摘要。"""

    status: str  # "succeeded" | "no_changes" | "dry_run"
    summary: str
    commit_sha: Optional[str] = None
    changed_tags: list[str] = field(default_factory=list)
    staged_targets: list[str] = field(default_factory=list)
    drive_backups: dict[str, str] = field(default_factory=dict)
    preflight: dict[str, Any] = field(default_factory=dict)


def validate_config(config: CloudUpdateConfig) -> None:
    """驗證 CLI／呼叫端參數格式與合法值。"""
    since_val = config.since.strip()
    if not _DATE_PATTERN.test(since_val) if hasattr(_DATE_PATTERN, "test") else not _DATE_PATTERN.match(since_val):
        raise ValueError(f"無效的 --since 日期格式，須為 YYYY-MM-DD：{config.since}")
    try:
        datetime.strptime(since_val, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"無效的 --since 日期數值：{config.since}") from exc

    if config.asr_mode not in ALLOWED_ASR_MODES:
        raise ValueError(f"不支援的 --asr-mode 參數：{config.asr_mode}")
    if config.vlm_mode not in ALLOWED_VLM_MODES:
        raise ValueError(f"不支援的 --vlm-mode 參數：{config.vlm_mode}")
    if config.match_ids and config.match_ids.strip():
        for part in config.match_ids.split(","):
            tok = part.strip()
            if tok and not tok.isdigit():
                raise ValueError(f"--match-ids 須為逗號分隔整數：{config.match_ids}")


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


def has_unmerged_conflict(porcelain_output: str) -> bool:
    """檢查 git status --porcelain 輸出是否包含未解決衝突狀態碼。"""
    for line in porcelain_output.splitlines():
        if len(line) >= 2 and line[:2] in _CONFLICT_CODES:
            return True
    return False


def normalize_clips_json_text(raw: str) -> Optional[str]:
    """正規化 player-clips.json 內容，排除 meta.generated_at 與各片段流水號 id。"""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    meta = parsed.get("meta")
    if isinstance(meta, dict):
        parsed["meta"] = {k: v for k, v in meta.items() if k != "generated_at"}

    players = parsed.get("players")
    if isinstance(players, dict):
        for player in players.values():
            if not isinstance(player, dict):
                continue
            matches = player.get("matches")
            if not isinstance(matches, list):
                continue
            for match in matches:
                if not isinstance(match, dict):
                    continue
                for clip_key in ("batting_clips", "pitching_clips", "fielding_clips"):
                    clip_list = match.get(clip_key)
                    if not isinstance(clip_list, list):
                        continue
                    match[clip_key] = [
                        {k: v for k, v in item.items() if k != "id"}
                        if isinstance(item, dict)
                        else item
                        for item in clip_list
                    ]
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True)


def normalize_clips_snapshot(json_path: Path) -> Optional[str]:
    """讀取並正規化 player-clips.json 快照。"""
    if not json_path.is_file():
        return None
    return normalize_clips_json_text(json_path.read_text(encoding="utf-8"))


def normalize_pirates_json_text(raw: str) -> Optional[str]:
    """正規化 pirates.json 內容，排除每次匯出皆會變動的 meta.generated_at。"""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    meta = parsed.get("meta")
    if isinstance(meta, dict):
        parsed["meta"] = {k: v for k, v in meta.items() if k != "generated_at"}
    return json.dumps(parsed, ensure_ascii=False, sort_keys=True)


def normalize_pirates_snapshot(json_path: Path) -> Optional[str]:
    """讀取並正規化 pirates.json 快照。"""
    if not json_path.is_file():
        return None
    return normalize_pirates_json_text(json_path.read_text(encoding="utf-8"))


def build_git_stage_targets(
    repo_root: Path,
    *,
    include_data_sync_files: bool = False,
) -> list[str]:
    """建立精準 git add 白名單，絕不納入快取、暫存檔或憑證。"""
    targets = [
        "data/pirates.db",
        "web/public/data/player-clips.json",
        "web/public/data/pirates.json",
    ]
    for rel in (
        "web/public/gameday",
        "data/review_pages",
        "data/player_clip_overrides.csv",
    ):
        if (repo_root / rel).exists():
            targets.append(rel)

    if include_data_sync_files:
        for rel in (
            "data/海盜隊網頁標題.csv",
            "data/youtube_videos.json",
            "data/youtube_match_mapping_report.csv",
            "data/youtube_manual_overrides.csv",
        ):
            if (repo_root / rel).exists():
                targets.append(rel)
    return targets


def _copy_missing_tree(src_dir: Path, dst_dir: Path) -> int:
    """將本地既有快取子目錄中尚未存在於 Drive 的檔案補齊過去。"""
    copied = 0
    for item in sorted(src_dir.rglob("*")):
        rel = item.relative_to(src_dir)
        target = dst_dir / rel
        if item.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif item.is_file() and not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(item, target)
            copied += 1
    return copied


def setup_drive_cache_symlinks(repo_root: Path, drive_data_dir: Path) -> dict[str, Path]:
    """保持 data/ 為真實 Git 目錄，僅將 .gitignore 內大型快取子目錄軟連結至 Google Drive。"""
    local_data = repo_root / "data"
    if local_data.is_symlink():
        raise RuntimeError(
            "偵測到 data/ 本身為軟連結，將破壞 Git 追蹤並覆蓋遠端最新 pirates.db！"
            "請先移除頂層 data symlink 並執行 git checkout -- data 後再建立分層快取軟連結。"
        )
    local_data.mkdir(parents=True, exist_ok=True)

    drive_data_dir.mkdir(parents=True, exist_ok=True)
    (drive_data_dir / "raw_html" / "matches").mkdir(parents=True, exist_ok=True)

    linked: dict[str, Path] = {}
    for sub in DRIVE_CACHE_SUBDIRS:
        target_sub = drive_data_dir / sub
        target_sub.mkdir(parents=True, exist_ok=True)
        local_sub = local_data / sub

        if local_sub.is_symlink():
            try:
                if local_sub.resolve() == target_sub.resolve():
                    linked[sub] = target_sub
                    continue
            except OSError:
                pass
            local_sub.unlink()
        elif local_sub.exists():
            if local_sub.is_dir():
                _copy_missing_tree(local_sub, target_sub)
                shutil.rmtree(local_sub)
            else:
                local_sub.unlink()

        os.symlink(str(target_sub), str(local_sub), target_is_directory=True)
        linked[sub] = target_sub
    return linked


@contextlib.contextmanager
def git_auth_env(github_token: Optional[str]) -> Iterator[dict[str, str]]:
    """建立記憶體級 GIT_ASKPASS 認證環境；Token 絕不寫入檔案或 .git/config。"""
    token = (github_token or "").strip()
    base_env = {
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
    }
    if not token:
        yield base_env
        return

    suffix = ".cmd" if os.name == "nt" else ".sh"
    fd, raw_path = tempfile.mkstemp(prefix="git_askpass_", suffix=suffix)
    askpass_path = Path(raw_path)
    try:
        os.close(fd)
        if os.name == "nt":
            script_body = (
                "@echo off\r\n"
                'set "PROMPT=%~1"\r\n'
                'if /I "%PROMPT:~0,8%"=="Username" (\r\n'
                "  echo x-access-token\r\n"
                ") else (\r\n"
                "  echo %GITHUB_PAT_FOR_ASKPASS%\r\n"
                ")\r\n"
            )
        else:
            script_body = (
                "#!/bin/sh\n"
                'case "$1" in\n'
                "  [Uu]sername*) printf '%s\\n' 'x-access-token' ;;\n"
                '  *) printf \'%s\\n\' "$GITHUB_PAT_FOR_ASKPASS" ;;\n'
                "esac\n"
            )
        askpass_path.write_text(script_body, encoding="utf-8")
        os.chmod(askpass_path, stat.S_IRWXU)

        yield {
            **base_env,
            "GIT_ASKPASS": str(askpass_path),
            "GITHUB_PAT_FOR_ASKPASS": token,
        }
    finally:
        try:
            askpass_path.unlink(missing_ok=True)
        except OSError:
            pass


def _run_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    extra_env: Optional[dict[str, str]] = None,
    stream: bool = True,
    secrets: Sequence[str] = (),
) -> subprocess.CompletedProcess[str]:
    """執行子程序，支援即時串流輸出與機密遮罩。"""
    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    if extra_env:
        env.update(extra_env)

    if not stream:
        proc = subprocess.run(
            list(cmd),
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return subprocess.CompletedProcess(
            args=proc.args,
            returncode=proc.returncode,
            stdout=sanitize_secret_text(proc.stdout or "", secrets),
            stderr=sanitize_secret_text(proc.stderr or "", secrets),
        )

    proc = subprocess.Popen(
        list(cmd),
        cwd=str(cwd),
        env=env,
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
    return subprocess.CompletedProcess(
        args=list(cmd),
        returncode=rc,
        stdout="".join(lines),
        stderr="",
    )


def _git_remote_cmd_prefix(has_token: bool) -> list[str]:
    """當使用 GIT_ASKPASS Token 時停用其他 credential helper，避免互動失敗。"""
    if has_token:
        return ["git", "-c", "credential.helper="]
    return ["git"]


def inspect_pending_media_videos(
    db_path: Path,
    *,
    since_date: str,
    match_ids: Optional[list[int]] = None,
    video_id_filter: Optional[str] = None,
    asr_mode: str = "voice_first",
    repo_root: Optional[Path] = None,
) -> dict[str, Any]:
    """檢查範圍內影片快取缺口，區分『已有 Drive 快取』與『需透過 yt-dlp 下載』清單。"""
    from src.clips_asr import _window_covered, compute_missing_windows, find_cached_audio
    from src.clips_scorebug import find_cached_video

    base_root = repo_root or ROOT
    resolved_db = db_path.resolve()
    if not resolved_db.is_file():
        return {
            "total_videos": 0,
            "missing_scorebug": [],
            "missing_asr": [],
            "need_download": [],
            "cached_media_hits": [],
        }

    conn = sqlite3.connect(f"{resolved_db.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    try:
        where_clauses = ["m.boxscore_url IS NOT NULL", "m.pbp_url IS NOT NULL", "m.match_date_iso >= ?"]
        params: list[Any] = [since_date]
        if match_ids:
            ph = ",".join("?" for _ in match_ids)
            where_clauses.append(f"m.id IN ({ph})")
            params.extend(match_ids)
        if video_id_filter:
            where_clauses.append("mv.video_id = ?")
            params.append(video_id_filter.strip())

        rows = conn.execute(
            f"""
            SELECT DISTINCT mv.video_id, COALESCE(yv.duration_sec, 0) AS duration_sec
            FROM match_videos mv
            JOIN matches m ON m.id = mv.match_id
            LEFT JOIN youtube_videos yv ON yv.video_id = mv.video_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY mv.video_id ASC
            """,
            tuple(params),
        ).fetchall()
    finally:
        conn.close()

    timeline_dir = base_root / "data" / "video_timelines"
    transcript_dir = base_root / "data" / "transcripts"

    missing_scorebug: list[str] = []
    missing_asr: list[str] = []
    need_download: list[str] = []
    cached_media_hits: list[str] = []

    for r in rows:
        vid = str(r["video_id"])
        dur_sec = int(r["duration_sec"] or 0)

        tl_path = timeline_dir / f"{vid}.json"
        need_sb = not tl_path.is_file()
        det_cnt = 0
        if not need_sb:
            try:
                tl_data = json.loads(tl_path.read_text(encoding="utf-8"))
                raw_scan = tl_data.get("raw_scan") if isinstance(tl_data, dict) else {}
                samples = raw_scan.get("samples", []) if isinstance(raw_scan, dict) else []
                det_cnt = sum(1 for s in samples if isinstance(s, dict) and s.get("detected"))
                if not dur_sec and isinstance(raw_scan, dict):
                    dur_sec = int(raw_scan.get("duration_sec") or 0)
            except (OSError, json.JSONDecodeError):
                need_sb = True

        need_tr = False
        if asr_mode != "off":
            tr_path = transcript_dir / f"{vid}.json"
            if not tr_path.is_file():
                if asr_mode == "voice_first" or det_cnt == 0:
                    need_tr = True
            elif asr_mode == "voice_first" and dur_sec > 60:
                try:
                    tr_data = json.loads(tr_path.read_text(encoding="utf-8"))
                    wins = [tuple(x) for x in tr_data.get("windows", []) if isinstance(x, (list, tuple)) and len(x) == 2]
                    if compute_missing_windows(0, dur_sec, wins, min_gap_sec=30):
                        need_tr = True
                except (OSError, json.JSONDecodeError):
                    need_tr = True
            elif det_cnt == 0 and dur_sec > 300:
                try:
                    tr_data = json.loads(tr_path.read_text(encoding="utf-8"))
                    wins = [tuple(x) for x in tr_data.get("windows", []) if isinstance(x, (list, tuple)) and len(x) == 2]
                    if not _window_covered((65, dur_sec - 30), wins):
                        need_tr = True
                except (OSError, json.JSONDecodeError):
                    need_tr = True

        if need_sb:
            missing_scorebug.append(vid)
        if need_tr:
            missing_asr.append(vid)

        if not need_sb and not need_tr:
            continue

        has_video = find_cached_video(vid) is not None
        has_audio = find_cached_audio(vid) is not None
        if need_sb:
            if has_video:
                cached_media_hits.append(vid)
            else:
                need_download.append(vid)
        elif need_tr:
            if has_audio or has_video:
                cached_media_hits.append(vid)
            else:
                need_download.append(vid)

    return {
        "total_videos": len(rows),
        "missing_scorebug": missing_scorebug,
        "missing_asr": missing_asr,
        "need_download": need_download,
        "cached_media_hits": cached_media_hits,
    }


def check_preflight_media_readiness(
    config: CloudUpdateConfig,
    *,
    match_ids: Optional[list[int]] = None,
) -> dict[str, Any]:
    """開跑前預檢缺快取新片與 YouTube 下載可用性，避免開啟 GPU 長任務後才被機房 IP 擋下。"""
    db_path = config.repo_root / "data" / "pirates.db"
    summary = inspect_pending_media_videos(
        db_path,
        since_date=config.since.strip(),
        match_ids=match_ids,
        video_id_filter=config.video_id,
        asr_mode=config.asr_mode,
        repo_root=config.repo_root,
    )
    need_dl = summary["need_download"]
    print(
        f"[Preflight] 範圍內影片 {summary['total_videos']} 支 | "
        f"缺 Scorebug={len(summary['missing_scorebug'])} | "
        f"缺 ASR={len(summary['missing_asr'])} | "
        f"Drive 預載命中={len(summary['cached_media_hits'])} | "
        f"需連網下載={len(need_dl)}",
        flush=True,
    )

    if not need_dl:
        print("  - 所有待處理影片皆已有快取或 Drive 預載檔，可零網路下載直接運算。", flush=True)
        return summary

    if config.align_only or config.skip_yt_preflight:
        print("  - 已略過 yt-dlp 連通性預檢。", flush=True)
        return summary

    cookies_path = (os.getenv("YT_COOKIES_PATH") or "").strip()
    cookies_args: list[str] = []
    if cookies_path:
        ck_res = verify_cookies_file(Path(cookies_path))
        auth_fields = ", ".join(ck_res["auth_cookie_names_found"]) if ck_res["auth_cookie_names_found"] else "無"
        print(
            f"  - Cookies 預檢：valid={ck_res['valid']} | YT Cookie 數={ck_res['youtube_cookies']} | "
            f"登入欄位={auth_fields}",
            flush=True,
        )
        if ck_res["valid"]:
            cookies_args = ["--cookies", cookies_path]
        else:
            for err in ck_res["errors"]:
                print(f"    ⚠️ {err}", flush=True)
    else:
        print("  - ⚠️ 未設定 YT_COOKIES_PATH；若 Colab 機房 IP 遭 YouTube 驗證擋下，請放置 cookies.txt 至 Drive。", flush=True)

    probe_vid = need_dl[0]
    if config.dry_run:
        print(f"  - [DRY-RUN] 將抽測 yt-dlp 可讀性之影片：{probe_vid}", flush=True)
        return summary

    probe_cmd = [
        config.python_exe,
        "-m",
        "yt_dlp",
        "--simulate",
        "--no-warnings",
        "--no-playlist",
        *cookies_args,
        f"https://www.youtube.com/watch?v={probe_vid}",
    ]
    probe_res = _run_subprocess(probe_cmd, cwd=config.repo_root, stream=False)
    if probe_res.returncode != 0:
        err_tail = (probe_res.stderr or probe_res.stdout or "").strip().splitlines()[-3:]
        err_preview = " | ".join(err_tail) if err_tail else f"exit={probe_res.returncode}"
        raise RuntimeError(
            f"YouTube Preflight 預檢失敗（待下載新片 {len(need_dl)} 支，抽測 {probe_vid} 失敗：{err_preview}）。\n"
            "請於本機執行 scripts/export_yt_cookies.py 更新 cookies.txt 並上傳至 Drive 的 data/cookies.txt，"
            "或先在本機執行 scripts/download_match_videos.py / download_match_audios.py 預載新片至 Google Drive。"
        )
    print(f"  - ✅ yt-dlp 預檢通過（抽測 {probe_vid} 可正常解析串流）。", flush=True)
    return summary


def check_remote_conflict_before_push(
    repo_root: Path,
    *,
    remote: str,
    branch: str,
    base_head_sha: str,
    protected_paths: Sequence[str],
    git_env: dict[str, str],
    has_token: bool,
    secrets: Sequence[str],
) -> tuple[bool, str]:
    """推送前檢查遠端是否出現併發提交，避免覆蓋每日排程更新的 pirates.db。"""
    git_prefix = _git_remote_cmd_prefix(has_token)
    fetch_res = _run_subprocess(
        [*git_prefix, "fetch", remote, branch],
        cwd=repo_root,
        extra_env=git_env,
        stream=False,
        secrets=secrets,
    )
    if fetch_res.returncode != 0:
        return False, f"git fetch {remote} {branch} 失敗：{fetch_res.stderr.strip()}"

    remote_sha_res = _run_subprocess(
        ["git", "rev-parse", f"{remote}/{branch}"],
        cwd=repo_root,
        extra_env=git_env,
        stream=False,
        secrets=secrets,
    )
    if remote_sha_res.returncode != 0:
        return False, f"無法解析 {remote}/{branch} SHA：{remote_sha_res.stderr.strip()}"
    remote_sha = remote_sha_res.stdout.strip()

    if remote_sha == base_head_sha:
        return True, "遠端分支無併發提交，可直接推送。"

    diff_res = _run_subprocess(
        ["git", "diff", "--name-only", f"{base_head_sha}..{remote}/{branch}"],
        cwd=repo_root,
        extra_env=git_env,
        stream=False,
        secrets=secrets,
    )
    if diff_res.returncode != 0:
        return False, f"無法比對遠端併發異動：{diff_res.stderr.strip()}"

    remote_changed = [line.strip() for line in diff_res.stdout.splitlines() if line.strip()]
    protected_set = set(protected_paths)
    protected_set.add("data/pirates.db")

    conflicts: list[str] = []
    for path_str in remote_changed:
        for p in protected_set:
            if path_str == p or path_str.startswith(f"{p.rstrip('/')}/"):
                conflicts.append(path_str)
                break

    if conflicts:
        return False, (
            f"偵測到執行期間 {remote}/{branch} 已更新衝突檔案（{', '.join(sorted(set(conflicts)))}），"
            "為避免二進位資料庫衝突已中止本次推送。所有快取與結果已安全備份於 Google Drive，請重新執行即可快速完成合併。"
        )

    rebase_res = _run_subprocess(
        [*git_prefix, "pull", "--rebase", remote, branch],
        cwd=repo_root,
        extra_env=git_env,
        stream=True,
        secrets=secrets,
    )
    if rebase_res.returncode != 0:
        _run_subprocess(["git", "rebase", "--abort"], cwd=repo_root, extra_env=git_env, stream=False)
        return False, "遠端無關提交 rebase 失敗，已自動中止 rebase，請檢查遠端狀態後重試。"

    return True, "已自動 rebase 遠端無衝突提交，準備推送。"


def backup_outputs_to_drive(repo_root: Path, drive_data_dir: Path) -> dict[str, str]:
    """驗證後以原子複製備份 pirates.db 與 player-clips.json 至 Google Drive。"""
    drive_data_dir.mkdir(parents=True, exist_ok=True)
    db_path = repo_root / "data" / "pirates.db"
    clips_json_path = repo_root / "web" / "public" / "data" / "player-clips.json"

    db_summary = inspect_db_summary(db_path)
    if not db_summary.get("valid"):
        raise RuntimeError(f"pirates.db 完整性檢查失敗，中止 Drive 備份：{db_summary.get('error')}")

    ok_json, msg_json = validate_player_clips_json(clips_json_path)
    if not ok_json:
        raise RuntimeError(f"player-clips.json 完整性檢查失敗，中止 Drive 備份：{msg_json}")

    backed_up: dict[str, str] = {}
    for label, src in (("pirates.db", db_path), ("player-clips.json", clips_json_path)):
        dst = drive_data_dir / label
        src_sha = compute_sha256(src)
        dst_sha = compute_sha256(dst) if dst.is_file() else None
        if src_sha != dst_sha:
            atomic_copy_file(src, dst)
            copied_sha = compute_sha256(dst)
            if copied_sha != src_sha:
                raise RuntimeError(f"備份 {label} 至 Drive 後 SHA-256 不一致")
        backed_up[label] = str(dst)
    return backed_up


def _build_clips_cmd(config: CloudUpdateConfig) -> list[str]:
    """組裝 clips_pipeline.py 指令參數。"""
    cmd = [
        config.python_exe,
        "-u",
        "src/clips_pipeline.py",
        "--since",
        config.since.strip(),
        "--asr-mode",
        config.asr_mode,
        "--vlm-mode",
        config.vlm_mode,
    ]
    if config.model and config.model.strip():
        cmd.extend(["--model", config.model.strip()])
    if config.match_ids and config.match_ids.strip():
        cmd.extend(["--match-ids", config.match_ids.strip()])
    if config.video_id and config.video_id.strip():
        cmd.extend(["--video-id", config.video_id.strip()])
    if config.force_realign:
        cmd.append("--force-realign")
    if config.force_scorebug and not config.align_only:
        cmd.append("--force-scorebug")
    if config.force_asr:
        cmd.append("--force-asr")
    if config.reset_vlm:
        cmd.append("--reset-vlm")
    if config.parse_only:
        cmd.append("--parse-only")
    if config.align_only:
        cmd.append("--align-only")
    return cmd


def _parse_match_ids(raw: Optional[str]) -> Optional[list[int]]:
    if not raw or not raw.strip():
        return None
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def run_cloud_clips_update(config: CloudUpdateConfig) -> CloudUpdateResult:
    """執行全雲端 5 步驟影片片段更新、驗證、Drive 備份與 GitHub 推送。"""
    validate_config(config)
    repo_root = config.repo_root.resolve()
    clips_json_path = repo_root / "web" / "public" / "data" / "player-clips.json"
    pirates_json_path = repo_root / "web" / "public" / "data" / "pirates.json"

    token = (config.github_token if config.github_token is not None else os.getenv("GITHUB_PAT", "")).strip()
    secrets = [token] if token else []
    has_token = bool(token)
    parsed_match_ids = _parse_match_ids(config.match_ids)

    if config.drive_data_dir is not None:
        linked = setup_drive_cache_symlinks(repo_root, config.drive_data_dir)
        print(f"[初始化] 已建立 {len(linked)} 個 Drive 快取軟連結（data/ 保持真實 Git 目錄）。", flush=True)

    with git_auth_env(token) as git_env:
        # 檢查目標追蹤路徑無未解決 Git 衝突
        pre_status = _run_subprocess(
            [
                "git",
                "status",
                "--porcelain",
                "--",
                "data/pirates.db",
                "web/public/data/player-clips.json",
                "web/public/data/pirates.json",
                "web/public/gameday",
                "data/review_pages",
            ],
            cwd=repo_root,
            extra_env=git_env,
            stream=False,
            secrets=secrets,
        )
        if pre_status.returncode != 0:
            raise RuntimeError(f"無法檢查 Git 工作區狀態：{pre_status.stderr.strip()}")
        if has_unmerged_conflict(pre_status.stdout):
            raise RuntimeError("偵測到未解決的 Git 衝突，請先清理後再執行。")

        # 步驟 1：同步遠端 main 最新賽事資料庫
        if config.auto_git_push and not config.skip_git_pull:
            print(f"[步驟 1/5] 正在執行 git pull --rebase {config.remote} {config.branch}...", flush=True)
            if not config.dry_run:
                git_prefix = _git_remote_cmd_prefix(has_token)
                pull_res = _run_subprocess(
                    [*git_prefix, "pull", "--rebase", config.remote, config.branch],
                    cwd=repo_root,
                    extra_env=git_env,
                    stream=True,
                    secrets=secrets,
                )
                if pull_res.returncode != 0:
                    raise RuntimeError(f"git pull --rebase {config.remote} {config.branch} 失敗。")
        else:
            print("[步驟 1/5] 略過 git pull --rebase。", flush=True)

        head_res = _run_subprocess(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            extra_env=git_env,
            stream=False,
            secrets=secrets,
        )
        if head_res.returncode != 0:
            raise RuntimeError(f"無法取得 HEAD SHA：{head_res.stderr.strip()}")
        base_head_sha = head_res.stdout.strip()

        def is_path_clean(rel_path: str) -> bool:
            r = _run_subprocess(
                ["git", "status", "--porcelain", "--", rel_path],
                cwd=repo_root,
                extra_env=git_env,
                stream=False,
                secrets=secrets,
            )
            return r.returncode == 0 and len(r.stdout.strip()) == 0

        def has_path_diff(rel_path: str) -> bool:
            r = _run_subprocess(
                ["git", "status", "--porcelain", "--", rel_path],
                cwd=repo_root,
                extra_env=git_env,
                stream=False,
                secrets=secrets,
            )
            return r.returncode == 0 and len(r.stdout.strip()) > 0

        clean_db_before = is_path_clean("data/pirates.db")
        clean_clips_before = is_path_clean("web/public/data/player-clips.json")
        clean_pirates_before = is_path_clean("web/public/data/pirates.json")
        before_clips_snap = normalize_clips_snapshot(clips_json_path)
        before_pirates_snap = normalize_pirates_snapshot(pirates_json_path)

        # 選用前導步驟：先同步官網當季最新賽果與 YouTube 清單
        if config.run_data_sync_first:
            sync_cmd = [config.python_exe, "-u", "run_pipeline.py", "--auto-current"]
            if config.discover:
                sync_cmd.append("--discover")
            print(f"[前導步驟] 執行：{' '.join(sync_cmd)}", flush=True)
            if not config.dry_run:
                sync_res = _run_subprocess(sync_cmd, cwd=repo_root, extra_env=git_env, stream=True, secrets=secrets)
                if sync_res.returncode != 0:
                    raise RuntimeError(f"run_pipeline.py 執行失敗（exit code {sync_res.returncode}）")

        # Preflight 媒體檢查
        preflight_summary = check_preflight_media_readiness(config, match_ids=parsed_match_ids)

        clips_cmd = _build_clips_cmd(config)
        pbp_cmd = [config.python_exe, "-u", "src/export_pbp_review.py", "--all"]
        export_clips_cmd = [config.python_exe, "-u", "src/export_clips_json.py"]
        export_json_cmd = [config.python_exe, "-u", "src/export_json.py"]
        verify_cmd = [config.python_exe, "-u", "src/verify.py"]

        if config.dry_run:
            print("[DRY-RUN] 預計依序執行以下指令：", flush=True)
            print(f"  - 步驟 2/5: {' '.join(clips_cmd)}", flush=True)
            print(f"  - 步驟 3/5: {' '.join(pbp_cmd)}", flush=True)
            print(f"  - 步驟 3/5: {' '.join(export_clips_cmd)}", flush=True)
            print(f"  - 步驟 3/5: {' '.join(export_json_cmd)}", flush=True)
            if not config.skip_verify:
                print(f"  - 步驟 3/5 (驗證閘道): {' '.join(verify_cmd)}", flush=True)
            stage_preview = build_git_stage_targets(repo_root, include_data_sync_files=config.run_data_sync_first)
            print(f"  - 步驟 5/5 (auto_git_push={config.auto_git_push}): stage {stage_preview}", flush=True)
            return CloudUpdateResult(
                status="dry_run",
                summary="Dry-run 預覽完成，未執行寫入或推送。",
                staged_targets=stage_preview,
                preflight=preflight_summary,
            )

        # 步驟 2：執行三軌影片定位管線
        print(f"[步驟 2/5] 執行：{' '.join(clips_cmd)}", flush=True)
        py_res = _run_subprocess(clips_cmd, cwd=repo_root, extra_env=git_env, stream=True, secrets=secrets)
        if py_res.returncode != 0:
            raise RuntimeError(f"clips_pipeline.py 執行失敗（exit code {py_res.returncode}）")

        # 步驟 3：產生 GameDay 網頁、同步雙 JSON 並執行驗證閘道
        print("[步驟 3/5] 正在執行 export_pbp_review.py --all 產生／更新 GameDay 網頁...", flush=True)
        pbp_res = _run_subprocess(pbp_cmd, cwd=repo_root, extra_env=git_env, stream=True, secrets=secrets)
        if pbp_res.returncode != 0:
            raise RuntimeError(f"export_pbp_review.py --all 執行失敗（exit code {pbp_res.returncode}）")

        print("[步驟 3/5] 正在重新匯出 player-clips.json 以寫入最新 gameday_url...", flush=True)
        ec_res = _run_subprocess(export_clips_cmd, cwd=repo_root, extra_env=git_env, stream=True, secrets=secrets)
        if ec_res.returncode != 0:
            raise RuntimeError(f"export_clips_json.py 執行失敗（exit code {ec_res.returncode}）")

        print("[步驟 3/5] 正在重新匯出 pirates.json 以同步主站 gameday_url...", flush=True)
        ej_res = _run_subprocess(export_json_cmd, cwd=repo_root, extra_env=git_env, stream=True, secrets=secrets)
        if ej_res.returncode != 0:
            raise RuntimeError(f"export_json.py 執行失敗（exit code {ej_res.returncode}）")

        if not config.skip_verify:
            print("[步驟 3/5] 正在執行強制驗證閘道 src/verify.py...", flush=True)
            vf_res = _run_subprocess(verify_cmd, cwd=repo_root, extra_env=git_env, stream=True, secrets=secrets)
            if vf_res.returncode != 0:
                raise RuntimeError(f"src/verify.py 驗證失敗（exit code {vf_res.returncode}），已中止提交與推送。")

        # 步驟 4：實質資料異動比對
        print("[步驟 4/5] 正在比對影片片段、GameDay 網頁與靜態 JSON 實質異動...", flush=True)
        after_clips_snap = normalize_clips_snapshot(clips_json_path)
        after_pirates_snap = normalize_pirates_snapshot(pirates_json_path)

        clips_changed = after_clips_snap is not None and (
            before_clips_snap is None or before_clips_snap != after_clips_snap
        )
        pirates_changed = after_pirates_snap is not None and (
            before_pirates_snap is None or before_pirates_snap != after_pirates_snap
        )
        gameday_changed = has_path_diff("web/public/gameday")
        review_pages_changed = has_path_diff("data/review_pages")
        overrides_changed = has_path_diff("data/player_clip_overrides.csv")

        sync_extra_changed = False
        if config.run_data_sync_first:
            for extra_rel in (
                "data/海盜隊網頁標題.csv",
                "data/youtube_videos.json",
                "data/youtube_match_mapping_report.csv",
                "data/youtube_manual_overrides.csv",
            ):
                if has_path_diff(extra_rel):
                    sync_extra_changed = True
                    break

        if (
            not clips_changed
            and not pirates_changed
            and not gameday_changed
            and not review_pages_changed
            and not overrides_changed
            and not sync_extra_changed
        ):
            print("  - 比對結果：無新增或異動的球員影片片段與 GameDay 網頁。", flush=True)
            restore_targets: list[str] = []
            if clean_db_before:
                restore_targets.append("data/pirates.db")
            if clean_clips_before:
                restore_targets.append("web/public/data/player-clips.json")
            if clean_pirates_before:
                restore_targets.append("web/public/data/pirates.json")
            if restore_targets:
                _run_subprocess(
                    ["git", "checkout", "--", *restore_targets],
                    cwd=repo_root,
                    extra_env=git_env,
                    stream=False,
                    secrets=secrets,
                )
                print("  - 已還原僅時間戳變動之檔案，保持工作區乾淨。", flush=True)
            return CloudUpdateResult(
                status="no_changes",
                summary="執行完成，無新增或異動的球員影片片段與 GameDay 網頁，已略過 Git 提交。",
                preflight=preflight_summary,
            )

        if not pirates_changed and clean_pirates_before:
            _run_subprocess(
                ["git", "checkout", "--", "web/public/data/pirates.json"],
                cwd=repo_root,
                extra_env=git_env,
                stream=False,
                secrets=secrets,
            )
        if not clips_changed and clean_clips_before:
            _run_subprocess(
                ["git", "checkout", "--", "web/public/data/player-clips.json"],
                cwd=repo_root,
                extra_env=git_env,
                stream=False,
                secrets=secrets,
            )

        changed_tags: list[str] = []
        if clips_changed:
            changed_tags.append("player-clips.json")
        if pirates_changed:
            changed_tags.append("pirates.json")
        if gameday_changed:
            changed_tags.append("web/public/gameday")
        if review_pages_changed:
            changed_tags.append("data/review_pages")
        if overrides_changed:
            changed_tags.append("player_clip_overrides.csv")
        if sync_extra_changed:
            changed_tags.append("sync_data_files")
        print(f"  - 偵測到實質異動項目：{', '.join(changed_tags)}", flush=True)

        # 步驟 5：先原子備份至 Google Drive，再視設定精準提交並推送至 GitHub
        drive_backups: dict[str, str] = {}
        if config.drive_data_dir is not None:
            drive_backups = backup_outputs_to_drive(repo_root, config.drive_data_dir)
            print(f"[步驟 5/5] 已安全備份至 Google Drive：{drive_backups}", flush=True)

        if not config.auto_git_push:
            return CloudUpdateResult(
                status="succeeded",
                summary="已完成雲端影片片段與 GameDay 網頁更新及 Drive 備份（依設定未自動推送 GitHub）。",
                changed_tags=changed_tags,
                drive_backups=drive_backups,
                preflight=preflight_summary,
            )

        stage_targets = build_git_stage_targets(
            repo_root,
            include_data_sync_files=config.run_data_sync_first,
        )
        print(f"[步驟 5/5] 正在暫存檔案：{', '.join(stage_targets)}", flush=True)
        add_res = _run_subprocess(
            ["git", "add", "--", *stage_targets],
            cwd=repo_root,
            extra_env=git_env,
            stream=True,
            secrets=secrets,
        )
        if add_res.returncode != 0:
            raise RuntimeError("git add 失敗")

        cached_diff_res = _run_subprocess(
            ["git", "diff", "--cached", "--quiet"],
            cwd=repo_root,
            extra_env=git_env,
            stream=False,
            secrets=secrets,
        )
        if cached_diff_res.returncode == 0:
            return CloudUpdateResult(
                status="no_changes",
                summary="執行完成，Git 暫存區無實質差異，已略過提交。",
                changed_tags=changed_tags,
                drive_backups=drive_backups,
                preflight=preflight_summary,
            )

        # 確保 repo 具備 git user.name / user.email
        for key, default_val in (("user.name", config.git_user_name), ("user.email", config.git_user_email)):
            chk = _run_subprocess(["git", "config", "--get", key], cwd=repo_root, extra_env=git_env, stream=False)
            if chk.returncode != 0 or not chk.stdout.strip():
                _run_subprocess(["git", "config", key, default_val], cwd=repo_root, extra_env=git_env, stream=False)

        commit_msg = config.commit_message or (
            DEFAULT_SYNC_AND_CLIPS_COMMIT_MSG if config.run_data_sync_first else DEFAULT_COMMIT_MSG
        )
        print(f"[步驟 5/5] 正在提交：{commit_msg}", flush=True)
        commit_res = _run_subprocess(
            ["git", "commit", "-m", commit_msg],
            cwd=repo_root,
            extra_env=git_env,
            stream=True,
            secrets=secrets,
        )
        if commit_res.returncode != 0:
            raise RuntimeError("git commit 失敗")

        sha_res = _run_subprocess(["git", "rev-parse", "--short", "HEAD"], cwd=repo_root, extra_env=git_env, stream=False)
        short_sha = sha_res.stdout.strip() if sha_res.returncode == 0 else None

        ok_push, push_msg = check_remote_conflict_before_push(
            repo_root,
            remote=config.remote,
            branch=config.branch,
            base_head_sha=base_head_sha,
            protected_paths=stage_targets,
            git_env=git_env,
            has_token=has_token,
            secrets=secrets,
        )
        if not ok_push:
            raise RuntimeError(push_msg)
        print(f"  - {push_msg}", flush=True)

        print(f"[步驟 5/5] 正在推送至 {config.remote} {config.branch}...", flush=True)
        git_prefix = _git_remote_cmd_prefix(has_token)
        push_res = _run_subprocess(
            [*git_prefix, "push", config.remote, config.branch],
            cwd=repo_root,
            extra_env=git_env,
            stream=True,
            secrets=secrets,
        )
        if push_res.returncode != 0:
            raise RuntimeError(
                f"git push {config.remote} {config.branch} 失敗，請確認 Colab Secrets 中的 GITHUB_PAT 具備 Contents: Read and write 權限。"
            )

        summary_msg = (
            f"已完成全雲端影片片段與 GameDay 網頁更新並推送至 GitHub（Commit {short_sha}），線上看板將自動部署。"
            if short_sha
            else "已完成全雲端影片片段與 GameDay 網頁更新並推送至 GitHub，線上看板將自動部署。"
        )
        print(f"[完成] {summary_msg}", flush=True)
        return CloudUpdateResult(
            status="succeeded",
            summary=summary_msg,
            commit_sha=short_sha,
            changed_tags=changed_tags,
            staged_targets=stage_targets,
            drive_backups=drive_backups,
            preflight=preflight_summary,
        )


def build_arg_parser() -> argparse.ArgumentParser:
    """建立命令列參數解析器（Token 一律從環境變數 GITHUB_PAT 讀取）。"""
    parser = argparse.ArgumentParser(description="台中小海盜 全雲端影片片段與 GameDay 網頁更新編排工具")
    parser.add_argument("--repo-root", type=Path, default=ROOT, help="專案 Git 工作目錄")
    parser.add_argument("--drive-data-dir", type=Path, default=None, help="Google Drive data 目錄（啟用分層軟連結與備份）")
    parser.add_argument("--setup-symlinks-only", action="store_true", help="僅建立 Drive 分層快取軟連結後結束")
    parser.add_argument("--since", type=str, default="2026-11-01", help="起始比賽日期 (YYYY-MM-DD)")
    parser.add_argument("--match-ids", type=str, default=None, help="指定處理之 match_id（逗號分隔）")
    parser.add_argument("--video-id", type=str, default=None, help="僅處理單支 video_id")
    parser.add_argument("--asr-mode", choices=ALLOWED_ASR_MODES, default="voice_first", help="ASR 語音精修模式")
    parser.add_argument("--model", type=str, default=None, help="指定 faster-whisper 模型（未指定時由管線自動選擇）")
    parser.add_argument("--vlm-mode", choices=ALLOWED_VLM_MODES, default="blind_only", help="軌道 C VLM 模式")
    parser.add_argument("--run-data-sync-first", action="store_true", help="先執行 run_pipeline.py --auto-current 同步官網賽果")
    parser.add_argument("--discover", action="store_true", help="搭配 --run-data-sync-first 探索全新聯賽")
    parser.add_argument("--parse-only", action="store_true", help="不連網抓取 myscore.games")
    parser.add_argument("--align-only", action="store_true", help="僅使用既有本地快取重新對齊")
    parser.add_argument("--force-realign", action="store_true", help="允許重算覆寫既有高信心片段（保留人工覆寫）")
    parser.add_argument("--force-scorebug", action="store_true", help="強制重掃 Scorebug")
    parser.add_argument("--force-asr", action="store_true", help="強制重轉錄 ASR")
    parser.add_argument("--reset-vlm", action="store_true", help="允許以軌道 A/B 覆蓋既有 VLM 片段")
    push_grp = parser.add_mutually_exclusive_group()
    push_grp.add_argument("--auto-git-push", dest="auto_git_push", action="store_true", default=True, help="啟用 Git pull/commit/push（預設）")
    push_grp.add_argument("--no-git-push", dest="auto_git_push", action="store_false", help="停用 Git 提交與推送")
    parser.add_argument("--skip-git-pull", action="store_true", help="略過開跑前 git pull --rebase")
    parser.add_argument("--skip-yt-preflight", action="store_true", help="略過 YouTube 下載可用性預檢")
    parser.add_argument("--skip-verify", action="store_true", help="略過 src/verify.py（僅供除錯）")
    parser.add_argument("--dry-run", action="store_true", help="僅顯示執行計畫與預檢統計，不實際寫入")
    parser.add_argument("--remote", type=str, default="origin", help="Git 遠端名稱")
    parser.add_argument("--branch", type=str, default="main", help="Git 分支名稱")
    parser.add_argument("--git-user-name", type=str, default="colab-clips-bot", help="Git commit 作者名稱")
    parser.add_argument("--git-user-email", type=str, default="colab-clips-bot@users.noreply.github.com", help="Git commit 作者信箱")
    parser.add_argument("--commit-message", type=str, default=None, help="自訂 commit 訊息（不可含 [skip ci]）")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI 進入點。"""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.setup_symlinks_only:
        if args.drive_data_dir is None:
            print("[錯誤] --setup-symlinks-only 必須同時指定 --drive-data-dir", file=sys.stderr)
            return 2
        linked = setup_drive_cache_symlinks(args.repo_root.resolve(), args.drive_data_dir)
        print(f"✅ 已完成 Drive 分層快取軟連結：{', '.join(linked.keys())}")
        return 0

    cfg = CloudUpdateConfig(
        repo_root=args.repo_root,
        drive_data_dir=args.drive_data_dir,
        since=args.since,
        match_ids=args.match_ids,
        video_id=args.video_id,
        asr_mode=args.asr_mode,
        model=args.model,
        vlm_mode=args.vlm_mode,
        run_data_sync_first=bool(args.run_data_sync_first),
        discover=bool(args.discover),
        parse_only=bool(args.parse_only),
        align_only=bool(args.align_only),
        force_realign=bool(args.force_realign),
        force_scorebug=bool(args.force_scorebug),
        force_asr=bool(args.force_asr),
        reset_vlm=bool(args.reset_vlm),
        auto_git_push=bool(args.auto_git_push),
        skip_git_pull=bool(args.skip_git_pull),
        skip_yt_preflight=bool(args.skip_yt_preflight),
        skip_verify=bool(args.skip_verify),
        dry_run=bool(args.dry_run),
        remote=args.remote,
        branch=args.branch,
        git_user_name=args.git_user_name,
        git_user_email=args.git_user_email,
        commit_message=args.commit_message,
    )

    res = run_cloud_clips_update(cfg)
    print(f"\n=== 雲端執行結果 ({res.status}) ===")
    print(res.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
