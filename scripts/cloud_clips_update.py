"""Colab + Google Drive 全雲端「更新影片片段與 GameDay 網頁」編排腳本 (scripts/cloud_clips_update.py)。

設計對齊 web/vite-plugin-local-clips.ts 的 5 步驟本機流程，並針對雲端環境補齊：
1. Git 同步（ensure_git_identity + git pull --rebase origin main），確保 /content/workspace/data/ 為真實 Git 目錄。
   - 僅將 .gitignore 內大型快取子目錄（raw_html, transcripts, video_timelines, scorebug_cache, vlm_cache）軟連結至 Google Drive。
   - 選用前導步驟（--run-data-sync-first）：可於週末賽後搶先執行 run_pipeline.py --auto-current。
2. Muse Google Drive 影片源整合與零複製軟連結池：
   - 優先掃描 MyDrive/yt_daily_job/cloud_sync_upload（支援 {YYYY-MM-DD}_{video_id}.mp4 等命名）與既有 Drive videos 目錄。
   - 支援 --muse-scope-mode muse_only（預設，精準對齊已上傳影片對應場次）與 --precache-unpublished（對官網尚無文字紀錄之影片先用 GPU 預熱 Scorebug + Whisper 快取）。
3. Preflight 檢查（CUDAExecutionProvider 防呆、Drive 命中檢查、0o600 Cookie 唯讀工作副本隔離、yt-dlp 連通預檢）＋ 最新三軌管線 (src/clips_pipeline.py)。
4. 產出 GameDay 網頁與審核總表 (src/export_pbp_review.py --all)、同步靜態 JSON (export_clips_json.py + export_json.py)，並通過強制驗證閘道 (src/verify.py)。
5. SQLite WAL 收斂 (PRAGMA wal_checkpoint(TRUNCATE))、實質異動比對、原子備份至 Drive、遠端併發衝突防護與精準 git add / commit / push origin main。
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import contextvars
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence, TextIO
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
from src.clips_manifest import (  # noqa: E402
    ALLOWED_MANIFEST_MODES,
    DEFAULT_MANIFEST_MODE,
    load_manifest_cache_by_video_id,
)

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

ALLOWED_MUSE_SCOPE_MODES: tuple[str, ...] = (
    "muse_only",
    "since_all",
)

ALLOWED_MUSE_ARCHIVE_MODES: tuple[str, ...] = (
    "keep",
    "move_to_processed",
    "move_to_videos",
)

# 嚴禁加上 [skip ci]，推送後才能自動觸發 .github/workflows/deploy-web.yml 部署線上看板
DEFAULT_COMMIT_MSG = "chore(clips): Colab 雲端更新球員影片片段與 GameDay 網頁"
DEFAULT_SYNC_AND_CLIPS_COMMIT_MSG = "chore(clips): Colab 雲端同步賽事、影片片段與 GameDay 網頁"
DEFAULT_GIT_USER_NAME = "Pirates Cloud Auto-Sync (Colab)"
DEFAULT_GIT_USER_EMAIL = "actions@users.noreply.github.com"

_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CONFLICT_CODES: frozenset[str] = frozenset({"UU", "AA", "DD", "AU", "UA", "DU", "UD"})
_EXACT_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_MUSE_DATED_ID_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_([A-Za-z0-9_-]{11})$")
_BRACKET_YT_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")


@dataclass
class CloudUpdateConfig:
    """雲端更新管線執行設定。"""

    repo_root: Path = ROOT
    drive_data_dir: Optional[Path] = None
    muse_upload_dir: Optional[Path] = None
    extra_video_dirs: tuple[Path, ...] = ()
    muse_scope_mode: str = "muse_only"
    muse_archive_mode: str = "keep"
    precache_unpublished: bool = True
    since: str = "2026-11-01"
    match_ids: Optional[str] = None
    video_id: Optional[str] = None
    manifest_mode: str = DEFAULT_MANIFEST_MODE
    asr_mode: str = "voice_first"
    model: Optional[str] = None
    upgrade_asr_model: bool = False
    vlm_mode: str = "blind_only"
    vlm_model: Optional[str] = None
    no_vlm_opencv_refine: bool = False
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
    require_gpu_provider: bool = False
    dry_run: bool = False
    remote: str = "origin"
    branch: str = "main"
    git_user_name: str = DEFAULT_GIT_USER_NAME
    git_user_email: str = DEFAULT_GIT_USER_EMAIL
    commit_message: Optional[str] = None
    github_token: Optional[str] = None
    log_file: Optional[Path] = None
    python_exe: str = sys.executable


@dataclass
class CloudUpdateResult:
    """雲端更新管線執行結果摘要。"""

    status: str  # "succeeded" | "no_changes" | "precached" | "dry_run"
    summary: str
    commit_sha: Optional[str] = None
    changed_tags: list[str] = field(default_factory=list)
    staged_targets: list[str] = field(default_factory=list)
    drive_backups: dict[str, str] = field(default_factory=dict)
    preflight: dict[str, Any] = field(default_factory=dict)
    precached_videos: list[str] = field(default_factory=list)
    muse_diagnostics: dict[str, Any] = field(default_factory=dict)
    archived_files: list[str] = field(default_factory=list)
    step_timings: dict[str, float] = field(default_factory=dict)


_ACTIVE_RUN_LOGGER: contextvars.ContextVar[Optional["RunLogger"]] = contextvars.ContextVar(
    "_ACTIVE_RUN_LOGGER", default=None
)


class RunLogger:
    """支援即時 stdout 輸出、機密遮罩與磁碟日誌持久化（含 fsync）的記錄器。"""

    def __init__(self, log_file: Optional[Path] = None, secrets: Sequence[str] = ()) -> None:
        self.log_file = Path(log_file) if log_file is not None else None
        self.secrets: tuple[str, ...] = tuple(secrets)
        self._fp: Optional[TextIO] = None
        if self.log_file is not None:
            self.log_file.parent.mkdir(parents=True, exist_ok=True)
            self._fp = self.log_file.open("a", encoding="utf-8", errors="replace")

    def write_raw(self, text: str) -> None:
        """輸出已包含或不含換行的字串（會自動套用機密遮罩）。"""
        safe = sanitize_secret_text(text, self.secrets)
        print(safe, end="", flush=True)
        if self._fp is not None:
            self._fp.write(safe)

    def log(self, message: str) -> None:
        """輸出單行訊息並立即刷新寫入日誌檔。"""
        safe = sanitize_secret_text(message, self.secrets)
        print(safe, flush=True)
        if self._fp is not None:
            self._fp.write(safe + "\n")
            self.flush_to_disk()

    def flush_to_disk(self) -> None:
        """強制將作業系統檔案緩衝區刷入磁碟。"""
        if self._fp is not None:
            self._fp.flush()
            try:
                os.fsync(self._fp.fileno())
            except OSError:
                pass

    def close(self) -> None:
        """關閉日誌檔案句柄。"""
        if self._fp is not None:
            self.flush_to_disk()
            self._fp.close()
            self._fp = None

    def __enter__(self) -> "RunLogger":
        self._cv_token = _ACTIVE_RUN_LOGGER.set(self)
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        _ACTIVE_RUN_LOGGER.reset(self._cv_token)
        self.close()


def validate_config(config: CloudUpdateConfig) -> None:
    """驗證 CLI／呼叫端參數格式與合法值。"""
    since_val = config.since.strip()
    if not _DATE_PATTERN.match(since_val):
        raise ValueError(f"無效的 --since 日期格式，須為 YYYY-MM-DD：{config.since}")
    try:
        datetime.strptime(since_val, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError(f"無效的 --since 日期數值：{config.since}") from exc

    if config.manifest_mode not in ALLOWED_MANIFEST_MODES:
        raise ValueError(f"不支援的 --manifest-mode 參數：{config.manifest_mode}")
    if config.asr_mode not in ALLOWED_ASR_MODES:
        raise ValueError(f"不支援的 --asr-mode 參數：{config.asr_mode}")
    if config.vlm_mode not in ALLOWED_VLM_MODES:
        raise ValueError(f"不支援的 --vlm-mode 參數：{config.vlm_mode}")
    if config.muse_scope_mode not in ALLOWED_MUSE_SCOPE_MODES:
        raise ValueError(f"不支援的 --muse-scope-mode 參數：{config.muse_scope_mode}")
    if config.muse_archive_mode not in ALLOWED_MUSE_ARCHIVE_MODES:
        raise ValueError(f"不支援的 --muse-archive-mode 參數：{config.muse_archive_mode}")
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
                for clip_key in ("batting_clips", "pitching_clips", "fielding_clips", "baserunning_clips"):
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
    """正規化 pirates.json 內容，排除 meta.generated_at、meta.last_fetched_at 與各隊 last_fetched_at。"""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None

    meta = parsed.get("meta")
    if isinstance(meta, dict):
        parsed["meta"] = {
            k: v for k, v in meta.items() if k not in ("generated_at", "last_fetched_at")
        }
    teams = parsed.get("teams")
    if isinstance(teams, list):
        parsed["teams"] = [
            {k: v for k, v in team.items() if k != "last_fetched_at"}
            if isinstance(team, dict)
            else team
            for team in teams
        ]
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
        "data/pipeline_state.json",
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


def prepare_working_cookies_file(source_cookies: Path, tmp_dir: Path) -> Path:
    """驗證來源 cookies.txt 後複製至獨立暫存工作副本並保護權限，確保 Drive 原檔唯讀不被改寫。"""
    src = Path(source_cookies)
    ck_res = verify_cookies_file(src)
    if not ck_res.get("valid"):
        err_msg = "; ".join(ck_res.get("errors") or ["格式不合法"])
        raise ValueError(f"cookies.txt 驗證失敗：{err_msg}")

    tmp_dir.mkdir(parents=True, exist_ok=True)
    dst = tmp_dir / "cookies_working.txt"
    shutil.copyfile(src, dst)
    try:
        os.chmod(dst, 0o600)
    except OSError:
        pass
    return dst


def ensure_git_identity(
    workspace_dir: Path,
    name: str = DEFAULT_GIT_USER_NAME,
    email: str = DEFAULT_GIT_USER_EMAIL,
    *,
    extra_env: Optional[dict[str, str]] = None,
) -> None:
    """確保目標 Git repo 具備 local user.name 與 user.email，避免全新容器執行 rebase/commit 失敗。"""
    for key, fallback_val in (("user.name", name), ("user.email", email)):
        chk = _run_subprocess(
            ["git", "config", "--get", key],
            cwd=workspace_dir,
            extra_env=extra_env,
            stream=False,
        )
        if chk.returncode != 0 or not chk.stdout.strip():
            set_res = _run_subprocess(
                ["git", "config", key, fallback_val],
                cwd=workspace_dir,
                extra_env=extra_env,
                stream=False,
            )
            if set_res.returncode != 0:
                raise RuntimeError(f"無法設定 Git {key}：{set_res.stderr.strip()}")


def finalize_sqlite_for_git(db_path: Path) -> None:
    """執行 PRAGMA wal_checkpoint(TRUNCATE) 收斂 SQLite WAL 頁面至主檔（不執行 VACUUM 以免膨脹 Git diff）。"""
    resolved = Path(db_path)
    if not resolved.is_file():
        return
    conn = sqlite3.connect(str(resolved))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        conn.commit()
    finally:
        conn.close()

    wal_path = Path(f"{resolved}-wal")
    if wal_path.exists() and wal_path.stat().st_size > 0:
        raise RuntimeError(f"SQLite WAL 收斂未完成，仍殘留非空檔案：{wal_path}")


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
    logger: Optional[RunLogger] = None,
) -> subprocess.CompletedProcess[str]:
    """執行子程序，支援即時串流輸出、日誌寫入與機密遮罩。"""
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
    active_logger = logger if logger is not None else _ACTIVE_RUN_LOGGER.get()
    lines: list[str] = []
    for line in proc.stdout:
        safe_line = sanitize_secret_text(line, secrets)
        lines.append(safe_line)
        if active_logger is not None:
            active_logger.write_raw(safe_line)
        else:
            print(safe_line, end="", flush=True)
    if active_logger is not None:
        active_logger.flush_to_disk()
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


def _emit(msg: str, logger: Optional[RunLogger], secrets: Sequence[str] = ()) -> None:
    if logger is not None:
        logger.log(msg)
    else:
        print(sanitize_secret_text(msg, secrets), flush=True)


def load_known_video_ids(db_path: Path) -> set[str]:
    """從唯讀 SQLite 資料庫讀取所有已知 YouTube video_id。"""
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


def _is_ignored_media_file(path: Path) -> bool:
    name_lower = path.name.lower()
    if path.suffix.lower() not in VIDEO_MEDIA_EXTS:
        return True
    if ".tmp." in name_lower or name_lower.endswith(_IGNORED_MEDIA_SUFFIXES):
        return True
    try:
        if not path.is_file() or path.stat().st_size <= MIN_VIDEO_BYTES:
            return True
    except OSError:
        return True
    return False


def extract_video_id_from_media_path(
    path: Path,
    known_video_ids: Optional[set[str]] = None,
) -> Optional[str]:
    """由影片檔案路徑解析 video_id（相容 {id}.mp4、Muse {YYYY-MM-DD}_{id}.mp4 及 標題 [{id}].mp4）。"""
    if _is_ignored_media_file(path):
        return None

    stem = path.stem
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


def _read_manifest_video_map(directory: Path) -> dict[Path, str]:
    """若目錄下存在 download_manifest.json，讀取實體檔案路徑至 video_id 輔助映射。"""
    manifest_path = directory / "download_manifest.json"
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return {}

    mapping: dict[Path, str] = {}
    for item in items:
        if not isinstance(item, dict):
            continue
        vid = str(item.get("video_id") or "").strip()
        if not vid:
            continue
        for key in ("file_path", "output_path", "filename"):
            raw_p = str(item.get(key) or "").strip()
            if not raw_p:
                continue
            cand = Path(raw_p)
            if not cand.is_absolute():
                cand = directory / cand.name
            if cand.is_file():
                mapping[cand.resolve()] = vid
                break
    return mapping


def _create_pool_link(src: Path, dst: Path) -> None:
    """建立軟連結至池內（Windows 無權限時退回 hardlink，維持零複製不搬檔）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        dst.unlink()
    try:
        os.symlink(str(src.resolve()), str(dst))
    except OSError as exc:
        if getattr(exc, "winerror", None) == 1314:
            os.link(str(src.resolve()), str(dst))
        else:
            raise


def stage_external_video_pool(
    source_dirs: Sequence[Path],
    pool_dir: Path,
    *,
    known_video_ids: Optional[set[str]] = None,
    muse_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """掃描 Muse 上傳目錄與既有 Drive 影片目錄，於本機 SSD 建立 {video_id}.mp4 零複製軟連結池。"""
    pool_dir.mkdir(parents=True, exist_ok=True)
    ordered_dirs: list[tuple[bool, Path]] = []
    seen_resolved: set[Path] = set()

    if muse_dir is not None:
        m_resolved = muse_dir.resolve()
        seen_resolved.add(m_resolved)
        ordered_dirs.append((True, muse_dir))

    for d in source_dirs:
        p = Path(d)
        try:
            p_resolved = p.resolve()
        except OSError:
            p_resolved = p
        if p_resolved in seen_resolved:
            continue
        seen_resolved.add(p_resolved)
        ordered_dirs.append((False, p))

    video_map: dict[str, Path] = {}
    muse_sources: dict[str, Path] = {}
    drive_sources: dict[str, Path] = {}
    ignored_count = 0

    for is_muse, src_dir in ordered_dirs:
        if not src_dir.exists() or not src_dir.is_dir():
            continue
        manifest_map = _read_manifest_video_map(src_dir)
        for cand in sorted(src_dir.rglob("*")):
            if not cand.is_file():
                continue
            if cand.suffix.lower() not in VIDEO_MEDIA_EXTS:
                continue
            if _is_ignored_media_file(cand):
                ignored_count += 1
                continue

            vid = manifest_map.get(cand.resolve()) or extract_video_id_from_media_path(
                cand, known_video_ids=known_video_ids
            )
            if not vid:
                ignored_count += 1
                continue

            if is_muse and vid not in muse_sources:
                muse_sources[vid] = cand
            elif not is_muse and vid not in drive_sources:
                drive_sources[vid] = cand

            if vid not in video_map:
                link_path = pool_dir / f"{vid}{cand.suffix.lower()}"
                _create_pool_link(cand, link_path)
                video_map[vid] = link_path

    return {
        "pool_dir": pool_dir,
        "video_map": video_map,
        "muse_sources": muse_sources,
        "drive_sources": drive_sources,
        "ignored_count": ignored_count,
    }


def resolve_muse_target_matches(
    db_path: Path,
    muse_video_ids: set[str],
    since_date: str,
) -> dict[str, Any]:
    """對照 Muse 資料夾內影片與 pirates.db，區分可對齊場次、缺文字場次、未綁定影片與過舊場次。"""
    if not muse_video_ids:
        return {
            "muse_video_count": 0,
            "playable_match_ids": [],
            "playable_video_ids": [],
            "missing_record_videos": [],
            "unbound_videos": [],
            "before_since_videos": [],
        }

    resolved_db = Path(db_path).resolve()
    if not resolved_db.is_file():
        return {
            "muse_video_count": len(muse_video_ids),
            "playable_match_ids": [],
            "playable_video_ids": [],
            "missing_record_videos": [],
            "unbound_videos": sorted(muse_video_ids),
            "before_since_videos": [],
        }

    conn = sqlite3.connect(f"{resolved_db.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.row_factory = sqlite3.Row
    try:
        ph = ",".join("?" for _ in muse_video_ids)
        rows = conn.execute(
            f"""
            SELECT mv.video_id, m.id AS match_id, m.match_date_iso, m.away_team, m.home_team,
                   m.away_score, m.home_score, m.boxscore_url, m.pbp_url
            FROM match_videos mv
            JOIN matches m ON m.id = mv.match_id
            WHERE mv.video_id IN ({ph})
            ORDER BY m.match_date_iso ASC, m.id ASC
            """,
            tuple(sorted(muse_video_ids)),
        ).fetchall()
    finally:
        conn.close()

    playable_match_ids: list[int] = []
    playable_video_ids: set[str] = set()
    missing_record_videos: list[dict[str, Any]] = []
    before_since_videos: list[dict[str, Any]] = []
    seen_bound_vids: set[str] = set()

    for r in rows:
        vid = str(r["video_id"])
        seen_bound_vids.add(vid)
        m_date = str(r["match_date_iso"] or "")
        if m_date and m_date < since_date:
            before_since_videos.append(
                {"video_id": vid, "match_id": int(r["match_id"]), "match_date_iso": m_date}
            )
            continue
        has_urls = bool(r["boxscore_url"] and r["pbp_url"])
        if has_urls:
            mid = int(r["match_id"])
            if mid not in playable_match_ids:
                playable_match_ids.append(mid)
            playable_video_ids.add(vid)
        else:
            missing_record_videos.append(
                {
                    "video_id": vid,
                    "match_id": int(r["match_id"]),
                    "match_date_iso": m_date,
                    "matchup": f"{r['away_team']} vs {r['home_team']}",
                }
            )

    unbound_videos = sorted(v for v in muse_video_ids if v not in seen_bound_vids)
    return {
        "muse_video_count": len(muse_video_ids),
        "playable_match_ids": playable_match_ids,
        "playable_video_ids": sorted(playable_video_ids),
        "missing_record_videos": missing_record_videos,
        "unbound_videos": unbound_videos,
        "before_since_videos": before_since_videos,
    }


def _probe_video_duration_sec(video_path: Path) -> int:
    """使用 ffprobe 讀取影片總秒數；無法讀取時回傳 0。"""
    ffprobe_exe = shutil.which("ffprobe")
    if not ffprobe_exe:
        return 0
    proc = subprocess.run(
        [
            ffprobe_exe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return 0
    try:
        return max(0, int(round(float((proc.stdout or "").strip()))))
    except ValueError:
        return 0


def _build_precache_asr_prompt(db_path: Path, video_id: str) -> str:
    """組裝預熱 ASR 用的棒球專有名詞提示詞（盡可能帶入 DB 已知對戰隊名）。"""
    teams: set[str] = set()
    resolved_db = Path(db_path).resolve()
    if resolved_db.is_file():
        conn = sqlite3.connect(f"{resolved_db.as_uri()}?mode=ro", uri=True)
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            rows = conn.execute(
                """
                SELECT m.away_team, m.home_team
                FROM match_videos mv
                JOIN matches m ON m.id = mv.match_id
                WHERE mv.video_id = ?
                """,
                (video_id,),
            ).fetchall()
            for away, home in rows:
                if away:
                    teams.add(str(away))
                if home:
                    teams.add(str(home))
        except sqlite3.OperationalError:
            pass
        finally:
            conn.close()
    team_clause = f"對戰隊伍：{'、'.join(sorted(teams))}。" if teams else "對戰隊伍：台中小海盜。"
    return (
        f"台灣少棒社區棒球轉播，{team_clause}"
        "常見詞彙：一局上、二局下、三振、四壞球保送、一壘安打、二壘安打、游擊手、三壘手、接殺、刺殺、換投。"
    )


def precache_unpublished_videos(
    video_sources: dict[str, Path],
    *,
    repo_root: Path,
    db_path: Path,
    manifest_mode: str = DEFAULT_MANIFEST_MODE,
    manifest_dir: Optional[Path] = None,
    asr_mode: str = "voice_first",
    model_size: Optional[str] = None,
    force_scorebug: bool = False,
    force_asr: bool = False,
    upgrade_asr_model: bool = False,
    logger: Optional[RunLogger] = None,
    secrets: Sequence[str] = (),
) -> dict[str, list[str]]:
    """對尚無官網文字紀錄／未綁定 DB 的影片預熱產出 Scorebug 與 Whisper 快取至 Drive（不修改 DB）。"""
    from src.clips_asr import (
        _get_whisper_model,
        _merge_windows,
        _resolve_whisper_config,
        _transcribe_audio_windows,
        compute_missing_windows,
    )
    from src.clips_scorebug import ScorebugOCR, scan_video_scorebug

    manifest_vids: set[str] = set()
    if manifest_mode != "off":
        mf_root = manifest_dir if manifest_dir is not None else (repo_root / "data" / "gemini_manifests")
        manifest_vids = set(load_manifest_cache_by_video_id(mf_root).keys())

    timeline_dir = repo_root / "data" / "video_timelines"
    transcript_dir = repo_root / "data" / "transcripts"
    timeline_dir.mkdir(parents=True, exist_ok=True)
    transcript_dir.mkdir(parents=True, exist_ok=True)

    precache_tmp = Path(tempfile.mkdtemp(prefix="pirates_precache_tmp_"))
    ocr: Optional[ScorebugOCR] = None
    whisper_model: Any = None
    resolved_model_name = _resolve_whisper_config(model_size)[0]

    scorebug_cached: list[str] = []
    asr_cached: list[str] = []
    already_cached: list[str] = []
    failed: list[str] = []

    try:
        for vid, src_path in sorted(video_sources.items()):
            if not src_path.is_file():
                continue

            if vid in manifest_vids:
                _emit(f"  [預熱略過-Manifest] {vid} 已有去敏 Manifest 快取，跳過 GPU OCR / Whisper 預熱。", logger, secrets)
                already_cached.append(vid)
                continue

            did_work = False
            tl_path = timeline_dir / f"{vid}.json"
            dur_sec = 0
            need_sb = force_scorebug or not tl_path.is_file()
            if not need_sb:
                try:
                    tl_data = json.loads(tl_path.read_text(encoding="utf-8"))
                    raw_scan = tl_data.get("raw_scan") if isinstance(tl_data, dict) else None
                    if not isinstance(raw_scan, dict):
                        need_sb = True
                    else:
                        dur_sec = int(raw_scan.get("duration_sec") or 0)
                except (OSError, json.JSONDecodeError):
                    need_sb = True

            if need_sb:
                try:
                    if ocr is None:
                        ocr = ScorebugOCR()
                    _emit(f"  [預熱快取-Scorebug] 正在掃描尚無官網文字影片 {vid} ({src_path.name})...", logger, secrets)
                    raw_scan = asyncio.run(scan_video_scorebug(src_path, vid, ocr, tmp_dir=precache_tmp))
                    dur_sec = int(raw_scan.get("duration_sec") or dur_sec or 0)
                    tl_path.write_text(
                        json.dumps({"raw_scan": raw_scan}, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                    )
                    scorebug_cached.append(vid)
                    did_work = True
                except Exception as exc:
                    _emit(f"  [WARN] 預熱 Scorebug {vid} 失敗：{exc}", logger, secrets)
                    failed.append(f"{vid}:scorebug")

            if asr_mode != "off":
                if dur_sec <= 0:
                    dur_sec = _probe_video_duration_sec(src_path)
                tr_path = transcript_dir / f"{vid}.json"
                if tr_path.is_file():
                    try:
                        cached_tr = json.loads(tr_path.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        cached_tr = {"video_id": vid, "windows": [], "segments": []}
                else:
                    cached_tr = {"video_id": vid, "windows": [], "segments": []}

                cached_wins = [tuple(x) for x in cached_tr.get("windows", []) if isinstance(x, (list, tuple)) and len(x) == 2]
                cached_model = str(cached_tr.get("model") or "").strip()
                need_full = bool(force_asr or (upgrade_asr_model and cached_model != resolved_model_name))

                target_wins: list[tuple[int, int]] = []
                if dur_sec > 60:
                    if need_full:
                        target_wins = [(0, dur_sec)]
                    else:
                        target_wins = compute_missing_windows(0, dur_sec, cached_wins, min_gap_sec=30)

                if target_wins:
                    try:
                        if whisper_model is None:
                            whisper_model = _get_whisper_model(model_size)
                        _emit(
                            f"  [預熱快取-Whisper] 正在轉錄尚無官網文字影片 {vid}（{len(target_wins)} 區段）...",
                            logger,
                            secrets,
                        )
                        prompt = _build_precache_asr_prompt(db_path, vid)
                        new_segs = _transcribe_audio_windows(
                            whisper_model, src_path, vid, target_wins, prompt, precache_tmp
                        )
                        if need_full:
                            merged_segs = list(new_segs)
                            merged_wins = _merge_windows(target_wins)
                        else:
                            merged_segs = [
                                s
                                for s in cached_tr.get("segments", [])
                                if not any((ws - 1) <= float(s["start"]) <= (we + 1) for ws, we in target_wins)
                            ]
                            merged_segs.extend(new_segs)
                            merged_wins = _merge_windows(cached_wins + target_wins)
                        merged_segs.sort(key=lambda s: (s["start"], s["end"]))
                        cached_tr["video_id"] = vid
                        cached_tr["segments"] = merged_segs
                        cached_tr["windows"] = [list(x) for x in merged_wins]
                        cached_tr["model"] = resolved_model_name
                        cached_tr["word_timestamps"] = True
                        tr_path.write_text(
                            json.dumps(cached_tr, ensure_ascii=False, indent=2) + "\n",
                            encoding="utf-8",
                        )
                        asr_cached.append(vid)
                        did_work = True
                    except Exception as exc:
                        _emit(f"  [WARN] 預熱 Whisper {vid} 失敗：{exc}", logger, secrets)
                        failed.append(f"{vid}:asr")

            if not did_work and tl_path.is_file() and (asr_mode == "off" or (transcript_dir / f"{vid}.json").is_file()):
                already_cached.append(vid)
    finally:
        shutil.rmtree(precache_tmp, ignore_errors=True)

    return {
        "scorebug_cached": scorebug_cached,
        "asr_cached": asr_cached,
        "already_cached": already_cached,
        "failed": failed,
    }


def archive_processed_muse_videos(
    muse_sources: dict[str, Path],
    processed_video_ids: set[str],
    archive_mode: str,
    *,
    muse_dir: Optional[Path] = None,
    drive_videos_dir: Optional[Path] = None,
) -> list[str]:
    """依設定處理完成對齊入庫後的 Muse 原始影片（預設 keep 不動原檔）。"""
    if archive_mode == "keep" or not processed_video_ids:
        return []

    archived: list[str] = []
    for vid in sorted(processed_video_ids):
        src = muse_sources.get(vid)
        if src is None or not src.is_file():
            continue
        if archive_mode == "move_to_processed":
            base_dir = muse_dir.parent if muse_dir is not None else src.parent.parent
            dst_dir = base_dir / "cloud_sync_processed"
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / src.name
            if dst.exists():
                dst = dst_dir / f"{src.stem}_{int(time.time())}{src.suffix}"
            shutil.move(str(src), str(dst))
            archived.append(str(dst))
        elif archive_mode == "move_to_videos":
            if drive_videos_dir is None:
                raise ValueError("muse_archive_mode='move_to_videos' 需要指定 drive_videos_dir")
            drive_videos_dir.mkdir(parents=True, exist_ok=True)
            dst = drive_videos_dir / f"{vid}{src.suffix.lower()}"
            if not dst.exists():
                shutil.move(str(src), str(dst))
                archived.append(str(dst))
    return archived


def _get_aligned_video_ids_for_matches(db_path: Path, match_ids: Sequence[int]) -> set[str]:
    """查詢資料庫中已完成入庫片段的 video_id（確保只歸檔真正已產出片段的影片）。"""
    if not match_ids:
        return set()
    resolved = Path(db_path).resolve()
    if not resolved.is_file():
        return set()
    conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
    conn.execute("PRAGMA foreign_keys = ON;")
    try:
        ph = ",".join("?" for _ in match_ids)
        rows = conn.execute(
            f"SELECT DISTINCT video_id FROM player_video_clips WHERE match_id IN ({ph});",
            tuple(int(m) for m in match_ids),
        ).fetchall()
        return {str(r[0]) for r in rows if r[0]}
    finally:
        conn.close()


def check_gpu_provider_readiness(
    require_gpu_provider: bool = False,
    *,
    logger: Optional[RunLogger] = None,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """檢查 ONNXRuntime CUDAExecutionProvider 是否就緒，防止靜默退回 CPU 拖慢 10 倍。"""
    has_nvidia_gpu = False
    if shutil.which("nvidia-smi"):
        smi = subprocess.run(["nvidia-smi"], capture_output=True, text=True)
        has_nvidia_gpu = smi.returncode == 0

    providers: list[str] = []
    ort_error: Optional[str] = None
    try:
        import onnxruntime as ort

        providers = list(ort.get_available_providers())
    except Exception as exc:
        ort_error = str(exc)

    cuda_ready = "CUDAExecutionProvider" in providers
    if (has_nvidia_gpu or require_gpu_provider) and not cuda_ready:
        _emit(
            "[CRITICAL WARN] ONNXRuntime GPU 加速未就緒，Scorebug OCR 將退回 CPU 模式！"
            f" (providers={providers or 'unavailable'}, err={ort_error or 'none'})",
            logger,
            secrets,
        )
        if require_gpu_provider:
            raise RuntimeError(
                "已啟用 --require-gpu-provider，但目前環境缺少 CUDAExecutionProvider，"
                "請確認已安裝 onnxruntime-gpu 與 CUDA 12 LD_LIBRARY_PATH 後重試。"
            )
    return {
        "has_nvidia_gpu": has_nvidia_gpu,
        "cuda_provider_ready": cuda_ready,
        "providers": providers,
    }


def inspect_pending_media_videos(
    db_path: Path,
    *,
    since_date: str,
    match_ids: Optional[list[int]] = None,
    video_id_filter: Optional[str] = None,
    manifest_mode: str = DEFAULT_MANIFEST_MODE,
    manifest_dir: Optional[Path] = None,
    asr_mode: str = "voice_first",
    repo_root: Optional[Path] = None,
    video_cache_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """檢查範圍內影片快取缺口，區分『已有 Drive/Muse 快取』與『需透過 yt-dlp 下載』清單。"""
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

    if manifest_mode == "only":
        return {
            "total_videos": 0,
            "missing_scorebug": [],
            "missing_asr": [],
            "need_download": [],
            "cached_media_hits": [],
        }

    manifest_vids: set[str] = set()
    if manifest_mode != "off":
        mf_root = manifest_dir if manifest_dir is not None else (base_root / "data" / "gemini_manifests")
        manifest_vids = set(load_manifest_cache_by_video_id(mf_root).keys())

    from src.clips_asr import _window_covered, compute_missing_windows, find_cached_audio
    from src.clips_scorebug import find_cached_video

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
        if vid in manifest_vids:
            # 具合格 Manifest 快取者走 Track M 免三軌，豁免 missing_scorebug / missing_asr / need_download
            continue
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

        has_video = find_cached_video(vid, cache_dir=video_cache_dir) is not None
        if not has_video and video_cache_dir is not None:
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
    video_cache_dir: Optional[Path] = None,
    cookies_tmp_dir: Optional[Path] = None,
    logger: Optional[RunLogger] = None,
    secrets: Sequence[str] = (),
) -> dict[str, Any]:
    """開跑前預檢缺快取新片與 YouTube 下載可用性，並為 cookies.txt 建立唯讀隔離工作副本。"""
    db_path = config.repo_root / "data" / "pirates.db"
    summary = inspect_pending_media_videos(
        db_path,
        since_date=config.since.strip(),
        match_ids=match_ids,
        video_id_filter=config.video_id,
        manifest_mode=config.manifest_mode,
        asr_mode=config.asr_mode,
        repo_root=config.repo_root,
        video_cache_dir=video_cache_dir,
    )
    need_dl = summary["need_download"]
    _emit(
        f"[Preflight] 範圍內影片 {summary['total_videos']} 支 | "
        f"缺 Scorebug={len(summary['missing_scorebug'])} | "
        f"缺 ASR={len(summary['missing_asr'])} | "
        f"Muse/Drive 預載命中={len(summary['cached_media_hits'])} | "
        f"需連網下載={len(need_dl)}",
        logger,
        secrets,
    )

    if not need_dl:
        _emit("  - 所有待處理影片皆已有快取或 Muse/Drive 預載檔，可零網路下載直接運算。", logger, secrets)
        return summary

    if config.align_only or config.skip_yt_preflight:
        _emit("  - 已略過 yt-dlp 連通性預檢。", logger, secrets)
        return summary

    cookies_path = (os.getenv("YT_COOKIES_PATH") or "").strip()
    cookies_args: list[str] = []
    if cookies_path:
        ck_res = verify_cookies_file(Path(cookies_path))
        auth_fields = ", ".join(ck_res["auth_cookie_names_found"]) if ck_res["auth_cookie_names_found"] else "無"
        _emit(
            f"  - Cookies 預檢：valid={ck_res['valid']} | YT Cookie 數={ck_res['youtube_cookies']} | "
            f"登入欄位={auth_fields}",
            logger,
            secrets,
        )
        if ck_res["valid"]:
            if cookies_tmp_dir is not None:
                working_ck = prepare_working_cookies_file(Path(cookies_path), cookies_tmp_dir)
                summary["working_cookies_path"] = str(working_ck)
                cookies_args = ["--cookies", str(working_ck)]
                _emit(f"  - 已建立唯讀隔離 Cookie 工作副本：{working_ck.name}（不寫回 Drive 原檔）", logger, secrets)
            else:
                cookies_args = ["--cookies", cookies_path]
        else:
            for err in ck_res["errors"]:
                _emit(f"    ⚠️ {err}", logger, secrets)
    else:
        _emit("  - ⚠️ 未設定 YT_COOKIES_PATH；若 Colab 機房 IP 遭 YouTube 驗證擋下，請放置 cookies.txt 至 Drive。", logger, secrets)

    probe_vid = need_dl[0]
    if config.dry_run:
        _emit(f"  - [DRY-RUN] 將抽測 yt-dlp 可讀性之影片：{probe_vid}", logger, secrets)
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
    probe_res = _run_subprocess(probe_cmd, cwd=config.repo_root, stream=False, secrets=secrets)
    if probe_res.returncode != 0:
        err_tail = (probe_res.stderr or probe_res.stdout or "").strip().splitlines()[-3:]
        err_preview = " | ".join(err_tail) if err_tail else f"exit={probe_res.returncode}"
        raise RuntimeError(
            f"YouTube Preflight 預檢失敗（待下載新片 {len(need_dl)} 支，抽測 {probe_vid} 失敗：{err_preview}）。\n"
            "請於本機無痕視窗匯出 cookies.txt 上傳至 Drive 的 data/cookies.txt，"
            "或透過 Meta Muse 將影片同步至 Google Drive yt_daily_job/cloud_sync_upload。"
        )
    _emit(f"  - ✅ yt-dlp 預檢通過（抽測 {probe_vid} 可正常解析串流）。", logger, secrets)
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
    protected_set.add("data/pipeline_state.json")

    conflicts: list[str] = []
    for path_str in remote_changed:
        for p in protected_set:
            if path_str == p or path_str.startswith(f"{p.rstrip('/')}/"):
                conflicts.append(path_str)
                break

    if conflicts:
        return False, (
            f"偵測到執行期間 {remote}/{branch} 已更新衝突檔案（{', '.join(sorted(set(conflicts)))}），"
            "為避免狀態指標與資料庫快照併發衝突已中止本次推送。所有快取與結果已安全備份於 Google Drive，請重新執行即可快速完成合併。"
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


def _build_clips_cmd(
    config: CloudUpdateConfig,
    *,
    effective_match_ids: Optional[list[int]] = None,
) -> list[str]:
    """組裝最新版 src/clips_pipeline.py 指令參數。"""
    cmd = [
        config.python_exe,
        "-u",
        "src/clips_pipeline.py",
        "--since",
        config.since.strip(),
        "--manifest-mode",
        config.manifest_mode,
        "--asr-mode",
        config.asr_mode,
        "--vlm-mode",
        config.vlm_mode,
    ]
    if config.model and config.model.strip():
        cmd.extend(["--model", config.model.strip()])
    if config.upgrade_asr_model:
        cmd.append("--upgrade-asr-model")
    if config.vlm_model and config.vlm_model.strip():
        cmd.extend(["--vlm-model", config.vlm_model.strip()])
    if config.no_vlm_opencv_refine:
        cmd.append("--no-vlm-opencv-refine")

    if effective_match_ids:
        cmd.extend(["--match-ids", ",".join(str(m) for m in effective_match_ids)])
    elif config.match_ids and config.match_ids.strip():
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
    """執行全雲端 5 步驟影片片段更新、無文字預熱快取、驗證、Drive 備份與 GitHub 推送。"""
    validate_config(config)
    repo_root = config.repo_root.resolve()
    db_path = repo_root / "data" / "pirates.db"
    clips_json_path = repo_root / "web" / "public" / "data" / "player-clips.json"
    pirates_json_path = repo_root / "web" / "public" / "data" / "pirates.json"

    token = (config.github_token if config.github_token is not None else os.getenv("GITHUB_PAT", "")).strip()
    secrets = [token] if token else []
    has_token = bool(token)
    parsed_match_ids = _parse_match_ids(config.match_ids)
    step_timings: dict[str, float] = {}

    # 獨立於 CLIPS_TMP_MEDIA_DIR 之外的暫存目錄，避免遭 clips_pipeline.py finally 清除
    pool_tmp_dir = Path(tempfile.mkdtemp(prefix="pirates_video_pool_"))
    cookies_tmp_dir = Path(tempfile.mkdtemp(prefix="pirates_cookies_work_"))

    with RunLogger(config.log_file, secrets=secrets) as logger:
        try:
            if config.drive_data_dir is not None:
                linked = setup_drive_cache_symlinks(repo_root, config.drive_data_dir)
                _emit(f"[初始化] 已建立 {len(linked)} 個 Drive 快取軟連結（data/ 保持真實 Git 目錄）。", logger, secrets)

            with git_auth_env(token) as git_env:
                pre_status = _run_subprocess(
                    [
                        "git",
                        "status",
                        "--porcelain",
                        "--",
                        "data/pipeline_state.json",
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

                # 步驟 1：注入 Git Author 身分並同步遠端 main 最新賽事資料庫
                t_step1 = time.perf_counter()
                ensure_git_identity(
                    repo_root,
                    name=config.git_user_name,
                    email=config.git_user_email,
                    extra_env=git_env,
                )
                if config.auto_git_push and not config.skip_git_pull:
                    _emit(f"[步驟 1/5] 正在執行 git pull --rebase {config.remote} {config.branch}...", logger, secrets)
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
                    _emit("[步驟 1/5] 略過 git pull --rebase。", logger, secrets)
                state_env = {**git_env, **({"GITHUB_PAT": token} if has_token else {})}
                state_pointer_path = repo_root / "data" / "pipeline_state.json"
                should_pull_state = (
                    not config.dry_run
                    and state_pointer_path.is_file()
                    and (
                        (config.auto_git_push and not config.skip_git_pull)
                        or not db_path.is_file()
                    )
                )
                if should_pull_state:
                    _emit("[步驟 1/5] 正在透過 state_store.py 拉取最新狀態快照 (db, durations)...", logger, secrets)
                    state_pull_res = _run_subprocess(
                        [
                            config.python_exe,
                            "-u",
                            "scripts/state_store.py",
                            "--repo-root",
                            str(repo_root),
                            "pull",
                            "--assets",
                            "db,durations",
                        ],
                        cwd=repo_root,
                        extra_env=state_env,
                        stream=True,
                        secrets=secrets,
                    )
                    if state_pull_res.returncode != 0:
                        raise RuntimeError(f"拉取最新狀態快照失敗（exit code {state_pull_res.returncode}）")
                step_timings["step1_git_sync_sec"] = round(time.perf_counter() - t_step1, 2)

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

                clean_clips_before = is_path_clean("web/public/data/player-clips.json")
                clean_pirates_before = is_path_clean("web/public/data/pirates.json")
                before_clips_snap = normalize_clips_snapshot(clips_json_path)
                before_pirates_snap = normalize_pirates_snapshot(pirates_json_path)

                # 選用前導步驟：先同步官網當季最新賽果與 YouTube 清單
                if config.run_data_sync_first:
                    t_sync = time.perf_counter()
                    sync_cmd = [config.python_exe, "-u", "run_pipeline.py", "--auto-current"]
                    if config.discover:
                        sync_cmd.append("--discover")
                    _emit(f"[前導步驟] 執行：{' '.join(sync_cmd)}", logger, secrets)
                    if not config.dry_run:
                        sync_res = _run_subprocess(
                            sync_cmd,
                            cwd=repo_root,
                            extra_env=git_env,
                            stream=True,
                            secrets=secrets,
                        )
                        if sync_res.returncode != 0:
                            raise RuntimeError(f"run_pipeline.py 執行失敗（exit code {sync_res.returncode}）")
                    step_timings["step0_data_sync_sec"] = round(time.perf_counter() - t_sync, 2)

                # 步驟 0：建立 Muse + Drive 零複製軟連結影片池
                raw_extra_dirs: list[Path] = [Path(p) for p in config.extra_video_dirs]
                env_video_dir = (os.getenv("CLIPS_VIDEO_CACHE_DIR") or "").strip()
                if env_video_dir:
                    raw_extra_dirs.append(Path(env_video_dir))

                known_vids = load_known_video_ids(db_path)
                pool_info: dict[str, Any] = {
                    "pool_dir": None,
                    "video_map": {},
                    "muse_sources": {},
                    "drive_sources": {},
                    "ignored_count": 0,
                }
                subproc_env = dict(git_env)
                video_cache_override: Optional[Path] = None

                has_any_video_source = (
                    (config.muse_upload_dir is not None and config.muse_upload_dir.exists())
                    or any(p.exists() for p in raw_extra_dirs)
                )
                if has_any_video_source:
                    pool_info = stage_external_video_pool(
                        raw_extra_dirs,
                        pool_tmp_dir,
                        known_video_ids=known_vids,
                        muse_dir=config.muse_upload_dir,
                    )
                    video_cache_override = pool_tmp_dir
                    subproc_env["CLIPS_VIDEO_CACHE_DIR"] = str(pool_tmp_dir)
                    _emit(
                        f"[影片快取池] Muse 命中={len(pool_info['muse_sources'])} 支 | "
                        f"Drive 既有名單={len(pool_info['drive_sources'])} 支 | "
                        f"池內總映射={len(pool_info['video_map'])} 支（零複製軟連結）",
                        logger,
                        secrets,
                    )

                muse_sources: dict[str, Path] = pool_info["muse_sources"]
                muse_diag: dict[str, Any] = {}
                effective_match_ids: Optional[list[int]] = parsed_match_ids
                run_clips_align = True

                if config.muse_upload_dir is not None and config.muse_upload_dir.exists():
                    muse_diag = resolve_muse_target_matches(
                        db_path,
                        set(muse_sources.keys()),
                        config.since.strip(),
                    )
                    _emit(
                        f"[Muse 診斷] 目錄影片={muse_diag['muse_video_count']} 支 | "
                        f"可對齊場次={len(muse_diag['playable_match_ids'])} 場 | "
                        f"缺官網網址={len(muse_diag['missing_record_videos'])} 支 | "
                        f"DB 未綁定={len(muse_diag['unbound_videos'])} 支",
                        logger,
                        secrets,
                    )
                    if muse_diag["missing_record_videos"]:
                        _emit(
                            f"  - 待官網補紀錄場次：{muse_diag['missing_record_videos']}",
                            logger,
                            secrets,
                        )
                    if muse_diag["unbound_videos"]:
                        _emit(
                            f"  - DB 尚未綁定 match_videos 之影片：{muse_diag['unbound_videos']}",
                            logger,
                            secrets,
                        )

                    if config.muse_scope_mode == "muse_only" and not parsed_match_ids and not config.video_id:
                        effective_match_ids = muse_diag["playable_match_ids"]
                        if not effective_match_ids:
                            run_clips_align = False
                            _emit(
                                "[Muse Scope] muse_only 模式下目前無已完成賽果/逐球文字之對應場次，將略過主對齊與 Git 提交。",
                                logger,
                                secrets,
                            )

                # GPU Provider 預檢（加固項目 7；manifest_mode=only 免 GPU 跳過）
                if config.manifest_mode != "only":
                    check_gpu_provider_readiness(
                        config.require_gpu_provider,
                        logger=logger,
                        secrets=secrets,
                    )

                # Preflight 媒體檢查（與隔離 Cookie 副本建立）
                preflight_summary: dict[str, Any] = {
                    "total_videos": 0,
                    "missing_scorebug": [],
                    "missing_asr": [],
                    "need_download": [],
                    "cached_media_hits": [],
                }
                if run_clips_align:
                    preflight_summary = check_preflight_media_readiness(
                        config,
                        match_ids=effective_match_ids,
                        video_cache_dir=video_cache_override,
                        cookies_tmp_dir=cookies_tmp_dir,
                        logger=logger,
                        secrets=secrets,
                    )
                    if preflight_summary.get("working_cookies_path"):
                        subproc_env["YT_COOKIES_PATH"] = str(preflight_summary["working_cookies_path"])

                clips_cmd = _build_clips_cmd(config, effective_match_ids=effective_match_ids)
                pbp_cmd = [config.python_exe, "-u", "src/export_pbp_review.py", "--all"]
                export_clips_cmd = [config.python_exe, "-u", "src/export_clips_json.py"]
                export_json_cmd = [config.python_exe, "-u", "src/export_json.py"]
                verify_cmd = [config.python_exe, "-u", "src/verify.py"]

                if config.dry_run:
                    _emit("[DRY-RUN] 預計依序執行以下指令：", logger, secrets)
                    if run_clips_align:
                        _emit(f"  - 步驟 2/5: {' '.join(clips_cmd)}", logger, secrets)
                        _emit(f"  - 步驟 3/5: {' '.join(pbp_cmd)}", logger, secrets)
                        _emit(f"  - 步驟 3/5: {' '.join(export_clips_cmd)}", logger, secrets)
                        _emit(f"  - 步驟 3/5: {' '.join(export_json_cmd)}", logger, secrets)
                        if not config.skip_verify:
                            _emit(f"  - 步驟 3/5 (驗證閘道): {' '.join(verify_cmd)}", logger, secrets)
                    else:
                        _emit("  - 步驟 2~5: 無可對齊之已發布文字場次，略過對齊與提交。", logger, secrets)
                    if config.precache_unpublished and muse_sources:
                        _emit(
                            f"  - 預熱快取檢查：{len(muse_sources)} 支 Muse 影片（若尚無官網文字且缺快取將執行 Scorebug + Whisper 預熱）",
                            logger,
                            secrets,
                        )
                    stage_preview = build_git_stage_targets(repo_root, include_data_sync_files=config.run_data_sync_first)
                    _emit(f"  - 步驟 5/5 (auto_git_push={config.auto_git_push}): stage {stage_preview}", logger, secrets)
                    return CloudUpdateResult(
                        status="dry_run",
                        summary="Dry-run 預覽完成，未執行寫入或推送。",
                        staged_targets=stage_preview,
                        preflight=preflight_summary,
                        muse_diagnostics=muse_diag,
                        step_timings=step_timings,
                    )

                # 步驟 2：執行最新版三軌影片定位管線
                if run_clips_align:
                    t_step2 = time.perf_counter()
                    _emit(f"[步驟 2/5] 執行：{' '.join(clips_cmd)}", logger, secrets)
                    py_res = _run_subprocess(
                        clips_cmd,
                        cwd=repo_root,
                        extra_env=subproc_env,
                        stream=True,
                        secrets=secrets,
                    )
                    step_timings["step2_clips_pipeline_sec"] = round(time.perf_counter() - t_step2, 2)
                    _emit(f"  - 步驟 2/5 完成，耗時 {step_timings['step2_clips_pipeline_sec']:.1f}s", logger, secrets)
                    if py_res.returncode != 0:
                        raise RuntimeError(f"clips_pipeline.py 執行失敗（exit code {py_res.returncode}）")

                # 尚無官網文字紀錄之 Muse 影片 GPU 預熱快取（只寫 Drive 快取子目錄，不動 DB；only 模式免 GPU 略過）
                precached_videos: list[str] = []
                if config.precache_unpublished and config.manifest_mode != "only" and not config.align_only and muse_sources:
                    t_precache = time.perf_counter()
                    _emit("[GPU 預熱] 檢查尚無官網文字紀錄或未進主流程之 Muse 影片快取狀態...", logger, secrets)
                    precache_res = precache_unpublished_videos(
                        muse_sources,
                        repo_root=repo_root,
                        db_path=db_path,
                        manifest_mode=config.manifest_mode,
                        asr_mode=config.asr_mode,
                        model_size=config.model,
                        force_scorebug=config.force_scorebug,
                        force_asr=config.force_asr,
                        upgrade_asr_model=config.upgrade_asr_model,
                        logger=logger,
                        secrets=secrets,
                    )
                    precached_videos = sorted(
                        set(precache_res["scorebug_cached"]) | set(precache_res["asr_cached"])
                    )
                    step_timings["precache_unpublished_sec"] = round(time.perf_counter() - t_precache, 2)
                    _emit(
                        f"  - [GPU 預熱完成] 新建 Scorebug={len(precache_res['scorebug_cached'])} | "
                        f"新建 ASR={len(precache_res['asr_cached'])} | 已有快取={len(precache_res['already_cached'])} | "
                        f"耗時 {step_timings['precache_unpublished_sec']:.1f}s",
                        logger,
                        secrets,
                    )

                if not run_clips_align:
                    if precached_videos:
                        return CloudUpdateResult(
                            status="precached",
                            summary=(
                                f"已完成 {len(precached_videos)} 支尚無官網文字紀錄影片之 GPU 預熱快取（已存 Drive），"
                                "待官網補上逐打席文字後即可秒速完成對齊與發布。"
                            ),
                            preflight=preflight_summary,
                            precached_videos=precached_videos,
                            muse_diagnostics=muse_diag,
                            step_timings=step_timings,
                        )
                    return CloudUpdateResult(
                        status="no_changes",
                        summary="muse_only 模式下目前無已完成官網文字紀錄之新場次，且快取皆已就緒，略過提交。",
                        preflight=preflight_summary,
                        muse_diagnostics=muse_diag,
                        step_timings=step_timings,
                    )

                # 步驟 3：產生 GameDay 網頁、同步雙 JSON 並執行驗證閘道（含 Drive FUSE I/O 耗時監控）
                raw_matches_dir = repo_root / "data" / "raw_html" / "matches"
                raw_html_count = sum(1 for _ in raw_matches_dir.glob("*.html")) if raw_matches_dir.is_dir() else 0
                _emit(
                    f"[步驟 3/5] 正在執行 export_pbp_review.py --all 產生／更新 GameDay 網頁（raw_html/matches={raw_html_count} 份）...",
                    logger,
                    secrets,
                )
                t_pbp = time.perf_counter()
                pbp_res = _run_subprocess(pbp_cmd, cwd=repo_root, extra_env=subproc_env, stream=True, secrets=secrets)
                step_timings["step3_export_pbp_review_sec"] = round(time.perf_counter() - t_pbp, 2)
                _emit(f"  - export_pbp_review.py 耗時 {step_timings['step3_export_pbp_review_sec']:.1f}s", logger, secrets)
                if pbp_res.returncode != 0:
                    raise RuntimeError(f"export_pbp_review.py --all 執行失敗（exit code {pbp_res.returncode}）")

                _emit("[步驟 3/5] 正在重新匯出 player-clips.json 以寫入最新 gameday_url...", logger, secrets)
                t_ec = time.perf_counter()
                ec_res = _run_subprocess(export_clips_cmd, cwd=repo_root, extra_env=subproc_env, stream=True, secrets=secrets)
                step_timings["step3_export_clips_json_sec"] = round(time.perf_counter() - t_ec, 2)
                if ec_res.returncode != 0:
                    raise RuntimeError(f"export_clips_json.py 執行失敗（exit code {ec_res.returncode}）")

                _emit("[步驟 3/5] 正在重新匯出 pirates.json 以同步主站 gameday_url...", logger, secrets)
                t_ej = time.perf_counter()
                ej_res = _run_subprocess(export_json_cmd, cwd=repo_root, extra_env=subproc_env, stream=True, secrets=secrets)
                step_timings["step3_export_json_sec"] = round(time.perf_counter() - t_ej, 2)
                if ej_res.returncode != 0:
                    raise RuntimeError(f"export_json.py 執行失敗（exit code {ej_res.returncode}）")

                if not config.skip_verify:
                    _emit("[步驟 3/5] 正在執行強制驗證閘道 src/verify.py...", logger, secrets)
                    t_vf = time.perf_counter()
                    vf_res = _run_subprocess(verify_cmd, cwd=repo_root, extra_env=subproc_env, stream=True, secrets=secrets)
                    step_timings["step3_verify_sec"] = round(time.perf_counter() - t_vf, 2)
                    if vf_res.returncode != 0:
                        raise RuntimeError(f"src/verify.py 驗證失敗（exit code {vf_res.returncode}），已中止提交與推送。")

                # 步驟 4：SQLite WAL 收斂與實質資料異動比對
                _emit("[步驟 4/5] 正在收斂 SQLite WAL 並比對影片片段、GameDay 網頁與靜態 JSON 實質異動...", logger, secrets)
                finalize_sqlite_for_git(db_path)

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
                    _emit("  - 比對結果：無新增或異動的球員影片片段與 GameDay 網頁。", logger, secrets)
                    restore_targets: list[str] = []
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
                        _emit("  - 已還原僅時間戳變動之檔案，保持工作區乾淨。", logger, secrets)
                    if precached_videos:
                        return CloudUpdateResult(
                            status="precached",
                            summary=f"無實質片段異動，但已完成 {len(precached_videos)} 支未發布影片之 GPU 預熱快取。",
                            preflight=preflight_summary,
                            precached_videos=precached_videos,
                            muse_diagnostics=muse_diag,
                            step_timings=step_timings,
                        )
                    return CloudUpdateResult(
                        status="no_changes",
                        summary="執行完成，無新增或異動的球員影片片段與 GameDay 網頁，已略過 Git 提交。",
                        preflight=preflight_summary,
                        muse_diagnostics=muse_diag,
                        step_timings=step_timings,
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
                _emit(f"  - 偵測到實質異動項目：{', '.join(changed_tags)}", logger, secrets)

                # 步驟 5：先 WAL 收斂並原子備份至 Drive，再精準提交與推送
                t_step5 = time.perf_counter()
                finalize_sqlite_for_git(db_path)

                drive_backups: dict[str, str] = {}
                if config.drive_data_dir is not None:
                    drive_backups = backup_outputs_to_drive(repo_root, config.drive_data_dir)
                    _emit(f"[步驟 5/5] 已安全備份至 Google Drive：{drive_backups}", logger, secrets)

                aligned_vids_for_archive: set[str] = set()
                if muse_sources and effective_match_ids:
                    aligned_vids_for_archive = _get_aligned_video_ids_for_matches(db_path, effective_match_ids) & set(
                        muse_sources.keys()
                    )

                if not config.auto_git_push:
                    drive_videos_dir = config.drive_data_dir.parent / "videos" if config.drive_data_dir is not None else None
                    archived = archive_processed_muse_videos(
                        muse_sources,
                        aligned_vids_for_archive,
                        config.muse_archive_mode,
                        muse_dir=config.muse_upload_dir,
                        drive_videos_dir=drive_videos_dir,
                    )
                    step_timings["step5_backup_push_sec"] = round(time.perf_counter() - t_step5, 2)
                    return CloudUpdateResult(
                        status="succeeded",
                        summary="已完成雲端影片片段與 GameDay 網頁更新及 Drive 備份（依設定未自動推送 GitHub）。",
                        changed_tags=changed_tags,
                        drive_backups=drive_backups,
                        preflight=preflight_summary,
                        precached_videos=precached_videos,
                        muse_diagnostics=muse_diag,
                        archived_files=archived,
                        step_timings=step_timings,
                    )

                if state_pointer_path.is_file():
                    _emit("[步驟 5/5] 正在透過 state_store.py 推送更新後之資料庫快照至 GitHub Releases...", logger, secrets)
                    state_push_res = _run_subprocess(
                        [
                            config.python_exe,
                            "-u",
                            "scripts/state_store.py",
                            "--repo-root",
                            str(repo_root),
                            "push",
                            "--assets",
                            "db",
                            "--source",
                            "cloud-clips-update",
                        ],
                        cwd=repo_root,
                        extra_env=state_env,
                        stream=True,
                        secrets=secrets,
                    )
                    if state_push_res.returncode == 5:
                        raise RuntimeError(
                            "偵測到遠端狀態快照併發衝突 (Exit 5)：遠端 main 已更新資料庫版本，已中止推送（結果已安全備份於 Google Drive）。"
                        )
                    if state_push_res.returncode != 0:
                        raise RuntimeError(
                            f"state_store.py push 失敗（exit code {state_push_res.returncode}），已中止推送（結果已安全備份於 Google Drive）。"
                        )

                stage_targets = build_git_stage_targets(
                    repo_root,
                    include_data_sync_files=config.run_data_sync_first,
                )
                _emit(f"[步驟 5/5] 正在暫存檔案：{', '.join(stage_targets)}", logger, secrets)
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
                        precached_videos=precached_videos,
                        muse_diagnostics=muse_diag,
                        step_timings=step_timings,
                    )

                ensure_git_identity(
                    repo_root,
                    name=config.git_user_name,
                    email=config.git_user_email,
                    extra_env=git_env,
                )

                commit_msg = config.commit_message or (
                    DEFAULT_SYNC_AND_CLIPS_COMMIT_MSG if config.run_data_sync_first else DEFAULT_COMMIT_MSG
                )
                _emit(f"[步驟 5/5] 正在提交：{commit_msg}", logger, secrets)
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
                _emit(f"  - {push_msg}", logger, secrets)

                _emit(f"[步驟 5/5] 正在推送至 {config.remote} {config.branch}...", logger, secrets)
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

                drive_videos_dir = config.drive_data_dir.parent / "videos" if config.drive_data_dir is not None else None
                archived = archive_processed_muse_videos(
                    muse_sources,
                    aligned_vids_for_archive,
                    config.muse_archive_mode,
                    muse_dir=config.muse_upload_dir,
                    drive_videos_dir=drive_videos_dir,
                )
                step_timings["step5_backup_push_sec"] = round(time.perf_counter() - t_step5, 2)

                summary_msg = (
                    f"已完成全雲端影片片段與 GameDay 網頁更新並推送至 GitHub（Commit {short_sha}），線上看板將自動部署。"
                    if short_sha
                    else "已完成全雲端影片片段與 GameDay 網頁更新並推送至 GitHub，線上看板將自動部署。"
                )
                _emit(f"[完成] {summary_msg}", logger, secrets)
                return CloudUpdateResult(
                    status="succeeded",
                    summary=summary_msg,
                    commit_sha=short_sha,
                    changed_tags=changed_tags,
                    staged_targets=stage_targets,
                    drive_backups=drive_backups,
                    preflight=preflight_summary,
                    precached_videos=precached_videos,
                    muse_diagnostics=muse_diag,
                    archived_files=archived,
                    step_timings=step_timings,
                )
        finally:
            shutil.rmtree(pool_tmp_dir, ignore_errors=True)
            shutil.rmtree(cookies_tmp_dir, ignore_errors=True)
            logger.flush_to_disk()


def build_arg_parser() -> argparse.ArgumentParser:
    """建立命令列參數解析器（Token 一律從環境變數 GITHUB_PAT 讀取）。"""
    parser = argparse.ArgumentParser(description="台中小海盜 全雲端影片片段與 GameDay 網頁更新編排工具")
    parser.add_argument("--repo-root", type=Path, default=ROOT, help="專案 Git 工作目錄")
    parser.add_argument("--drive-data-dir", type=Path, default=None, help="Google Drive data 目錄（啟用分層軟連結與備份）")
    parser.add_argument("--muse-upload-dir", type=Path, default=None, help="Meta Muse 上傳影片之 Google Drive 目錄")
    parser.add_argument("--extra-video-dir", type=Path, action="append", default=[], help="額外預載影片搜尋目錄（可重複指定）")
    parser.add_argument("--muse-scope-mode", choices=ALLOWED_MUSE_SCOPE_MODES, default="muse_only", help="Muse 影片處理範圍模式")
    parser.add_argument("--muse-archive-mode", choices=ALLOWED_MUSE_ARCHIVE_MODES, default="keep", help="完成對齊後之 Muse 影片處置方式")
    precache_grp = parser.add_mutually_exclusive_group()
    precache_grp.add_argument("--precache-unpublished", dest="precache_unpublished", action="store_true", default=True, help="官網尚無文字紀錄之影片先做 GPU 預熱快取（預設）")
    precache_grp.add_argument("--no-precache-unpublished", dest="precache_unpublished", action="store_false", help="略過尚無文字紀錄影片的預熱快取")
    parser.add_argument("--setup-symlinks-only", action="store_true", help="僅建立 Drive 分層快取軟連結後結束")
    parser.add_argument("--since", type=str, default="2026-11-01", help="起始比賽日期 (YYYY-MM-DD)")
    parser.add_argument("--match-ids", type=str, default=None, help="指定處理之 match_id（逗號分隔）")
    parser.add_argument("--video-id", type=str, default=None, help="僅處理單支 video_id")
    parser.add_argument(
        "--manifest-mode",
        choices=ALLOWED_MANIFEST_MODES,
        default=DEFAULT_MANIFEST_MODE,
        help=f"Track M Manifest 快速通道模式 (預設 {DEFAULT_MANIFEST_MODE})",
    )
    parser.add_argument("--asr-mode", choices=ALLOWED_ASR_MODES, default="voice_first", help="ASR 語音精修模式")
    parser.add_argument("--model", type=str, default=None, help="指定 faster-whisper 模型（未指定時由管線自動選擇）")
    parser.add_argument("--upgrade-asr-model", action="store_true", help="透傳 --upgrade-asr-model 升級舊版模型逐字稿")
    parser.add_argument("--vlm-mode", choices=ALLOWED_VLM_MODES, default="blind_only", help="軌道 C VLM 模式")
    parser.add_argument("--vlm-model", type=str, default=None, help="指定軌道 C Gemini VLM 模型名稱")
    parser.add_argument("--no-vlm-opencv-refine", action="store_true", help="停用軌道 C OpenCV 局部微調")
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
    parser.add_argument("--require-gpu-provider", action="store_true", help="若無 ONNXRuntime CUDAExecutionProvider 立即中止")
    parser.add_argument("--dry-run", action="store_true", help="僅顯示執行計畫與預檢統計，不實際寫入")
    parser.add_argument("--remote", type=str, default="origin", help="Git 遠端名稱")
    parser.add_argument("--branch", type=str, default="main", help="Git 分支名稱")
    parser.add_argument("--git-user-name", type=str, default=DEFAULT_GIT_USER_NAME, help="Git commit 作者名稱")
    parser.add_argument("--git-user-email", type=str, default=DEFAULT_GIT_USER_EMAIL, help="Git commit 作者信箱")
    parser.add_argument("--commit-message", type=str, default=None, help="自訂 commit 訊息（不可含 [skip ci]）")
    parser.add_argument("--log-file", type=Path, default=None, help="將完整執行日誌（含機密遮罩）寫入指定磁碟路徑")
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
        muse_upload_dir=args.muse_upload_dir,
        extra_video_dirs=tuple(args.extra_video_dir or []),
        muse_scope_mode=args.muse_scope_mode,
        muse_archive_mode=args.muse_archive_mode,
        precache_unpublished=bool(args.precache_unpublished),
        since=args.since,
        match_ids=args.match_ids,
        video_id=args.video_id,
        manifest_mode=args.manifest_mode,
        asr_mode=args.asr_mode,
        model=args.model,
        upgrade_asr_model=bool(args.upgrade_asr_model),
        vlm_mode=args.vlm_mode,
        vlm_model=args.vlm_model,
        no_vlm_opencv_refine=bool(args.no_vlm_opencv_refine),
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
        require_gpu_provider=bool(args.require_gpu_provider),
        dry_run=bool(args.dry_run),
        remote=args.remote,
        branch=args.branch,
        git_user_name=args.git_user_name,
        git_user_email=args.git_user_email,
        commit_message=args.commit_message,
        log_file=args.log_file,
    )

    res = run_cloud_clips_update(cfg)
    print(f"\n=== 雲端執行結果 ({res.status}) ===")
    print(res.summary)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
