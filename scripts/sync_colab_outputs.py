"""Colab 運算結果安全同步回本機工具 (scripts/sync_colab_outputs.py)。

將 notebooks/colab_pipeline_runner.ipynb 運算後寫入 Google Drive
（預設：G:\\我的雲端硬碟\\pirates_baseball\\data\\）之安全白名單項目複製回本機對應位置：
1. player-clips.json -> web/public/data/player-clips.json
2. transcripts/、video_timelines/、vlm_cache/、scorebug_cache/ -> data/<name>/
3. pirates.db -> 先將本機舊檔重新命名備份至 data/poc_eval/pirates_backup_<時間戳>.db，
   再將 Drive 新版檔案複製至 data/pirates.db（可透過 --skip-db 略過）。

設計原則：
- 預設僅複製不刪除 Google Drive 原檔，亦不刪除本機既有額外檔案。
- 嚴格白名單模式：絕不觸碰 videos/、raw_html/、*.csv、youtube_videos.json 等檔案。
- 寫入前先進行 JSON/SQLite 完整性驗證與 SHA-256 內容比對，並以暫存檔 + os.replace 原子覆蓋。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

DEFAULT_DRIVE_DATA_DIR = Path(r"G:\我的雲端硬碟\pirates_baseball\data")
DEFAULT_LOCAL_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_BACKUP_REL_DIR = Path("data/poc_eval")

WHITELIST_CACHE_DIRS: tuple[str, ...] = (
    "transcripts",
    "video_timelines",
    "vlm_cache",
    "scorebug_cache",
)
CLIPS_JSON_SRC_NAME = "player-clips.json"
CLIPS_JSON_DST_REL_PATH = Path("web/public/data/player-clips.json")
DB_SRC_NAME = "pirates.db"
DB_DST_REL_PATH = Path("data/pirates.db")

IGNORED_FILENAMES: frozenset[str] = frozenset({"thumbs.db", "desktop.ini", ".ds_store"})
IGNORED_SUFFIXES: frozenset[str] = frozenset({".tmp", ".part", ".crdownload", ".partial"})
REQUIRED_CLIPS_TOP_KEYS: tuple[str, ...] = ("schema_version", "meta", "players")
REQUIRED_DB_TABLES: tuple[str, ...] = ("matches", "player_video_clips")


@dataclass
class SyncBucketResult:
    """單一白名單項目（單檔或單一快取目錄）的同步統計結果。"""

    name: str
    source: Path
    target: Path
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0
    ignored_temp: int = 0
    missing_source: bool = False
    warnings: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)


@dataclass
class DbSyncResult:
    """pirates.db 備份與同步結果。"""

    status: str
    source: Path
    target: Path
    backup_path: Optional[Path] = None
    local_before: dict[str, Any] = field(default_factory=dict)
    drive_source: dict[str, Any] = field(default_factory=dict)
    warning: Optional[str] = None
    error: Optional[str] = None


def is_ignored_system_or_temp_file(path: Path) -> bool:
    """判斷是否為應自動略過的系統檔、隱藏檔或雲端同步暫存檔。"""
    name = path.name
    lower_name = name.lower()
    if lower_name in IGNORED_FILENAMES:
        return True
    if name.startswith("."):
        return True
    if path.suffix.lower() in IGNORED_SUFFIXES:
        return True
    return False


def compute_sha256(path: Path) -> str:
    """以串流方式計算檔案的 SHA-256 十六進位摘要。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def atomic_copy_file(src: Path, dst: Path) -> None:
    """透過同目錄暫存檔與 os.replace 安全原子複製覆蓋目標檔案。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst.parent / f".sync_tmp_{os.getpid()}_{dst.name}"
    try:
        shutil.copy2(src, tmp_path)
        os.replace(tmp_path, dst)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def validate_player_clips_json(path: Path) -> tuple[bool, str]:
    """驗證 player-clips.json 是否完整且符合預期結構。"""
    if not path.is_file():
        return False, "來源檔案不存在"
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, f"無法讀取檔案屬性: {exc}"
    if size == 0:
        return False, "檔案大小為 0 bytes"

    try:
        raw_text = path.read_text(encoding="utf-8")
        data = json.loads(raw_text)
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        return False, f"JSON 解析失敗: {exc}"

    if not isinstance(data, dict):
        return False, "頂層 JSON 必須為物件 (dict)"

    missing_keys = [k for k in REQUIRED_CLIPS_TOP_KEYS if k not in data]
    if missing_keys:
        return False, f"缺少必要頂層欄位: {', '.join(missing_keys)}"

    if not isinstance(data["players"], dict):
        return False, "players 欄位必須為物件 (dict)"

    return True, "ok"


def validate_cache_file(path: Path) -> tuple[bool, str]:
    """驗證快取檔案非空；若為 .json 則驗證可正常解析。"""
    if is_ignored_system_or_temp_file(path):
        return False, "系統或同步暫存檔"
    if not path.is_file():
        return False, "非一般檔案"
    try:
        size = path.stat().st_size
    except OSError as exc:
        return False, f"無法讀取檔案屬性: {exc}"
    if size == 0:
        return False, "檔案大小為 0 bytes"

    if path.suffix.lower() == ".json":
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
            return False, f"JSON 解析失敗: {exc}"

    return True, "ok"


def inspect_db_summary(db_path: Path) -> dict[str, Any]:
    """以唯讀模式檢查 SQLite 資料庫狀態並統計場次與片段筆數。"""
    summary: dict[str, Any] = {
        "exists": False,
        "valid": False,
        "path": str(db_path),
        "size_bytes": 0,
        "mtime_iso": None,
        "matches_count": None,
        "clips_count": None,
        "latest_match_date": None,
        "error": None,
    }
    if not db_path.is_file():
        summary["error"] = "檔案不存在"
        return summary

    summary["exists"] = True
    try:
        stat = db_path.stat()
        summary["size_bytes"] = int(stat.st_size)
        summary["mtime_iso"] = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    except OSError as exc:
        summary["error"] = f"無法讀取檔案資訊: {exc}"
        return summary

    if summary["size_bytes"] == 0:
        summary["error"] = "資料庫檔案大小為 0 bytes"
        return summary

    conn: Optional[sqlite3.Connection] = None
    try:
        resolved = db_path.resolve()
        conn = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True)
        conn.execute("PRAGMA foreign_keys = ON;")
        check_row = conn.execute("PRAGMA quick_check;").fetchone()
        if not check_row or str(check_row[0]).lower() != "ok":
            summary["error"] = f"PRAGMA quick_check 未通過: {check_row[0] if check_row else 'unknown'}"
            return summary

        tables = {
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        }
        missing_tables = [t for t in REQUIRED_DB_TABLES if t not in tables]
        if missing_tables:
            summary["error"] = f"缺少必要資料表: {', '.join(missing_tables)}"
            return summary

        matches_row = conn.execute("SELECT COUNT(*), MAX(match_date_iso) FROM matches").fetchone()
        clips_row = conn.execute("SELECT COUNT(*) FROM player_video_clips").fetchone()
        summary["matches_count"] = int(matches_row[0]) if matches_row else 0
        summary["latest_match_date"] = str(matches_row[1]) if matches_row and matches_row[1] else None
        summary["clips_count"] = int(clips_row[0]) if clips_row else 0
        summary["valid"] = True
        return summary
    except sqlite3.Error as exc:
        summary["error"] = f"SQLite 檢查失敗: {exc}"
        return summary
    finally:
        if conn is not None:
            conn.close()


def build_unique_backup_path(backup_dir: Path, timestamp: Optional[str] = None) -> Path:
    """產生不覆蓋既有備份檔的唯一 pirates.db 備份路徑。"""
    ts = timestamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    candidate = backup_dir / f"pirates_backup_{ts}.db"
    if not candidate.exists():
        return candidate

    idx = 1
    while True:
        numbered = backup_dir / f"pirates_backup_{ts}_{idx}.db"
        if not numbered.exists():
            return numbered
        idx += 1


def sync_player_clips_json(
    drive_data_dir: Path,
    local_root: Path,
    *,
    dry_run: bool = False,
    verbose: bool = False,
) -> SyncBucketResult:
    """驗證並同步 player-clips.json 至本機 web/public/data/player-clips.json。"""
    src = drive_data_dir / CLIPS_JSON_SRC_NAME
    dst = local_root / CLIPS_JSON_DST_REL_PATH
    result = SyncBucketResult(name=CLIPS_JSON_SRC_NAME, source=src, target=dst)

    if not src.is_file():
        result.missing_source = True
        result.warnings.append(f"來源缺少 {CLIPS_JSON_SRC_NAME}，已略過")
        return result

    ok, reason = validate_player_clips_json(src)
    if not ok:
        result.skipped += 1
        msg = f"[攔截] {CLIPS_JSON_SRC_NAME} 驗證失敗（{reason}），保留本機既有檔案"
        result.warnings.append(msg)
        if verbose:
            result.details.append(msg)
        return result

    dst_exists = dst.is_file()
    if dst_exists and compute_sha256(src) == compute_sha256(dst):
        result.unchanged += 1
        if verbose:
            result.details.append(f"[無變更] {CLIPS_JSON_DST_REL_PATH}")
        return result

    if not dry_run:
        atomic_copy_file(src, dst)

    if dst_exists:
        result.updated += 1
        action_tag = "預計覆蓋" if dry_run else "已覆蓋"
    else:
        result.added += 1
        action_tag = "預計新增" if dry_run else "已新增"

    if verbose:
        result.details.append(f"[{action_tag}] {CLIPS_JSON_DST_REL_PATH}")
    return result


def sync_cache_dir(
    drive_data_dir: Path,
    local_root: Path,
    cache_name: str,
    *,
    dry_run: bool = False,
    verbose: bool = False,
) -> SyncBucketResult:
    """同步單一白名單快取目錄至本機 data/<cache_name>/（僅增補與覆蓋，不刪本機舊檔）。"""
    src_dir = drive_data_dir / cache_name
    dst_dir = local_root / "data" / cache_name
    result = SyncBucketResult(name=f"data/{cache_name}/", source=src_dir, target=dst_dir)

    if not src_dir.is_dir():
        result.missing_source = True
        result.warnings.append(f"來源缺少資料夾 {cache_name}/，已略過")
        return result

    for src_file in sorted(src_dir.rglob("*")):
        if not src_file.is_file():
            continue

        rel = src_file.relative_to(src_dir)
        if is_ignored_system_or_temp_file(src_file) or any(part.startswith(".") for part in rel.parts):
            result.ignored_temp += 1
            continue

        ok, reason = validate_cache_file(src_file)
        if not ok:
            result.skipped += 1
            msg = f"[攔截] {cache_name}/{rel.as_posix()} ({reason})，未覆蓋本機檔案"
            result.warnings.append(msg)
            if verbose:
                result.details.append(msg)
            continue

        dst_file = dst_dir / rel
        dst_exists = dst_file.is_file()
        if dst_exists and compute_sha256(src_file) == compute_sha256(dst_file):
            result.unchanged += 1
            continue

        if not dry_run:
            atomic_copy_file(src_file, dst_file)

        if dst_exists:
            result.updated += 1
            action_tag = "預計覆蓋" if dry_run else "已覆蓋"
        else:
            result.added += 1
            action_tag = "預計新增" if dry_run else "已新增"

        if verbose:
            result.details.append(f"[{action_tag}] data/{cache_name}/{rel.as_posix()}")

    return result


def sync_pirates_db(
    drive_data_dir: Path,
    local_root: Path,
    backup_dir: Path,
    *,
    dry_run: bool = False,
    skip_db: bool = False,
    verbose: bool = False,
) -> DbSyncResult:
    """先重新命名備份本機 pirates.db，再安全複製雲端硬碟 pirates.db 回本機。"""
    src_db = drive_data_dir / DB_SRC_NAME
    dst_db = local_root / DB_DST_REL_PATH

    local_summary = inspect_db_summary(dst_db)
    drive_summary = inspect_db_summary(src_db)

    if skip_db:
        return DbSyncResult(
            status="skipped_by_flag",
            source=src_db,
            target=dst_db,
            local_before=local_summary,
            drive_source=drive_summary,
        )

    if not drive_summary["exists"] or not drive_summary["valid"]:
        err_msg = drive_summary.get("error") or "來源 pirates.db 無效"
        return DbSyncResult(
            status="skipped_invalid",
            source=src_db,
            target=dst_db,
            local_before=local_summary,
            drive_source=drive_summary,
            error=f"來源資料庫檢查失敗（{err_msg}），本機 data/pirates.db 維持不變",
        )

    local_exists = dst_db.is_file()
    if local_exists and compute_sha256(dst_db) == compute_sha256(src_db):
        return DbSyncResult(
            status="unchanged",
            source=src_db,
            target=dst_db,
            local_before=local_summary,
            drive_source=drive_summary,
        )

    backup_path = build_unique_backup_path(backup_dir) if local_exists else None

    warning_msg: Optional[str] = None
    if (
        local_summary.get("valid")
        and drive_summary.get("matches_count") is not None
        and local_summary.get("matches_count") is not None
        and int(drive_summary["matches_count"]) < int(local_summary["matches_count"])
    ):
        warning_msg = (
            f"注意：雲端硬碟 pirates.db 場次數 ({drive_summary['matches_count']}) "
            f"少於本機舊檔 ({local_summary['matches_count']})；"
            f"本機舊檔{'將' if dry_run else '已'}安全備份供比對。"
        )

    status = "updated" if local_exists else "added"
    if dry_run:
        return DbSyncResult(
            status=status,
            source=src_db,
            target=dst_db,
            backup_path=backup_path,
            local_before=local_summary,
            drive_source=drive_summary,
            warning=warning_msg,
        )

    dst_db.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_db.parent / f".sync_tmp_{os.getpid()}_{dst_db.name}"
    moved_to_backup = False
    try:
        src_sha = compute_sha256(src_db)
        shutil.copy2(src_db, tmp_path)
        if compute_sha256(tmp_path) != src_sha:
            raise RuntimeError("複製後 pirates.db SHA-256 校驗不一致，已中止覆蓋")

        if local_exists and backup_path is not None:
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst_db), str(backup_path))
            moved_to_backup = True

        os.replace(tmp_path, dst_db)
    except Exception:
        if moved_to_backup and backup_path is not None and backup_path.is_file() and not dst_db.exists():
            try:
                shutil.move(str(backup_path), str(dst_db))
            except OSError:
                pass
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise

    if verbose:
        print(f"[{'已覆蓋' if local_exists else '已新增'}] {DB_DST_REL_PATH}")

    return DbSyncResult(
        status=status,
        source=src_db,
        target=dst_db,
        backup_path=backup_path,
        local_before=local_summary,
        drive_source=drive_summary,
        warning=warning_msg,
    )


def parse_only_caches(raw: Optional[str]) -> list[str]:
    """解析 --only-caches 逗號分隔清單並驗證皆在白名單內。"""
    if raw is None:
        return list(WHITELIST_CACHE_DIRS)
    selected: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if not name:
            continue
        if name not in WHITELIST_CACHE_DIRS:
            valid_list = ", ".join(WHITELIST_CACHE_DIRS)
            raise ValueError(f"不支援的快取目錄名稱 '{name}'，允許項目：{valid_list}")
        if name not in selected:
            selected.append(name)
    if not selected:
        raise ValueError("--only-caches 不可為空")
    return selected


def run_sync(
    *,
    drive_data_dir: Path,
    local_root: Path,
    db_backup_dir: Path,
    dry_run: bool = False,
    skip_clips_json: bool = False,
    skip_db: bool = False,
    cache_names: Optional[list[str]] = None,
    verbose: bool = False,
) -> dict[str, Any]:
    """執行完整白名單同步流程並回傳結構化報告資料。"""
    if not drive_data_dir.is_dir():
        raise FileNotFoundError(f"找不到 Google Drive 來源目錄：{drive_data_dir}")
    if not local_root.is_dir():
        raise FileNotFoundError(f"找不到本機專案根目錄：{local_root}")

    selected_caches = cache_names if cache_names is not None else list(WHITELIST_CACHE_DIRS)
    buckets: list[SyncBucketResult] = []

    if not skip_clips_json:
        buckets.append(
            sync_player_clips_json(
                drive_data_dir,
                local_root,
                dry_run=dry_run,
                verbose=verbose,
            )
        )

    for cache_name in selected_caches:
        buckets.append(
            sync_cache_dir(
                drive_data_dir,
                local_root,
                cache_name,
                dry_run=dry_run,
                verbose=verbose,
            )
        )

    db_result = sync_pirates_db(
        drive_data_dir,
        local_root,
        db_backup_dir,
        dry_run=dry_run,
        skip_db=skip_db,
        verbose=verbose,
    )

    return {
        "dry_run": dry_run,
        "drive_data_dir": drive_data_dir,
        "local_root": local_root,
        "db_backup_dir": db_backup_dir,
        "buckets": buckets,
        "db_result": db_result,
    }


def _fmt_db_line(label: str, info: dict[str, Any]) -> str:
    """將 inspect_db_summary 結果格式化為單行易讀文字。"""
    if not info.get("exists"):
        return f"  - {label}: 不存在"
    if not info.get("valid"):
        return (
            f"  - {label}: 異常 ({info.get('error')}) | "
            f"大小={info.get('size_bytes', 0):,} bytes | 時間={info.get('mtime_iso')}"
        )
    return (
        f"  - {label}: 時間={info.get('mtime_iso')} | "
        f"大小={info.get('size_bytes', 0):,} bytes | "
        f"matches={info.get('matches_count')} 場 | "
        f"clips={info.get('clips_count')} 筆 | "
        f"最新日期={info.get('latest_match_date') or '-'}"
    )


def format_sync_report(report: dict[str, Any], *, verbose: bool = False) -> str:
    """格式化繁體中文同步報告與後續比對／Git 提醒。"""
    lines: list[str] = []
    mode_label = "【DRY-RUN 預演模式（未寫入任何檔案）】" if report["dry_run"] else "【同步完成（Drive 原檔完整保留）】"
    lines.append(f"=== Colab 運算輸出安全同步報告 {mode_label} ===")
    lines.append(f"來源目錄：{report['drive_data_dir']}")
    lines.append(f"本機專案：{report['local_root']}")
    lines.append("")
    lines.append("[1] 白名單資料與快取同步統計：")

    clips_changed = False
    for b in report["buckets"]:
        if b.name == CLIPS_JSON_SRC_NAME and (b.added > 0 or b.updated > 0):
            clips_changed = True
        status_note = " (來源不存在)" if b.missing_source else ""
        lines.append(
            f"  - {b.name:<22} 新增={b.added:>3}, 覆蓋={b.updated:>3}, "
            f"無變更={b.unchanged:>3}, 異常攔截={b.skipped:>2}"
            + (f", 略過暫存={b.ignored_temp}" if b.ignored_temp else "")
            + status_note
        )
        if verbose:
            for d in b.details:
                lines.append(f"      {d}")
        for w in b.warnings:
            lines.append(f"      [警告] {w}")

    db_res: DbSyncResult = report["db_result"]
    lines.append("")
    lines.append("[2] SQLite 資料庫 (data/pirates.db) 備份與同步狀態：")
    lines.append(_fmt_db_line("本機舊檔 (同步前)", db_res.local_before))
    lines.append(_fmt_db_line("雲端硬碟 (Drive)", db_res.drive_source))

    if db_res.status == "skipped_by_flag":
        lines.append("  -> 狀態：已依 --skip-db 參數略過，未修改 data/pirates.db")
    elif db_res.status == "skipped_invalid":
        lines.append(f"  -> 狀態：[已攔截] {db_res.error}")
    elif db_res.status == "unchanged":
        lines.append("  -> 狀態：兩邊 SHA-256 內容完全一致，無須備份或覆蓋")
    elif db_res.status in ("updated", "added"):
        verb = "預計" if report["dry_run"] else "已"
        if db_res.backup_path is not None:
            lines.append(f"  -> 備份：{verb}將本機舊檔重新命名備份至 {db_res.backup_path}")
        lines.append(f"  -> 狀態：{verb}{'覆蓋' if db_res.status == 'updated' else '新增'} {db_res.target}")
        if db_res.warning:
            lines.append(f"  -> [警告] {db_res.warning}")

    lines.append("")
    lines.append("[3] 後續比對與 Git 操作提醒：")
    if db_res.backup_path is not None and db_res.status in ("updated", "added"):
        lines.append("  - 新舊資料庫片段差異比對指令：")
        lines.append(
            f'    .venv\\Scripts\\python.exe scripts/analyze_colab_realign.py '
            f'--before-db "{db_res.backup_path}" --after-db "data/pirates.db"'
        )
    lines.append("  - 快取資料夾 (data/transcripts 等) 與 data/poc_eval/ 備份檔皆在 .gitignore 忽略清單內。")
    if clips_changed or db_res.status in ("updated", "added"):
        lines.append("  - 狀態與受 Git 追蹤檔案有變更或預計變更：")
        if db_res.status in ("updated", "added"):
            lines.append("    1) 先執行驗算：.venv\\Scripts\\python.exe src/verify.py")
            lines.append(
                '    2) 上傳資料庫快照：.venv\\Scripts\\python.exe scripts/state_store.py push --assets db --source "local:sync-colab"'
            )
            lines.append(
                "    3) 確認 data/pipeline_state.json 與 web/public/data/player-clips.json 差異後再 commit/push（勿提交 data/pirates.db）。"
            )
        else:
            lines.append(
                "    建議執行 .venv\\Scripts\\python.exe src/verify.py 與 git status 確認後再 commit/push web/public/data/player-clips.json。"
            )

    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    """建立命令列參數解析器。"""
    parser = argparse.ArgumentParser(
        description="將 Google Drive 上 Colab 運算產出之安全白名單檔案複製回本機（含 pirates.db 先備份再覆蓋）"
    )
    parser.add_argument(
        "--drive-data-dir",
        type=Path,
        default=DEFAULT_DRIVE_DATA_DIR,
        help=f"Google Drive data 來源目錄（預設：{DEFAULT_DRIVE_DATA_DIR}）",
    )
    parser.add_argument(
        "--local-root",
        type=Path,
        default=DEFAULT_LOCAL_ROOT,
        help=f"本機專案根目錄（預設：{DEFAULT_LOCAL_ROOT}）",
    )
    parser.add_argument(
        "--db-backup-dir",
        type=Path,
        default=None,
        help="本機 pirates.db 備份存放目錄（預設：<local-root>/data/poc_eval）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="僅預演顯示將新增／覆蓋／備份／攔截之項目，不寫入或搬移任何檔案",
    )
    parser.add_argument(
        "--skip-clips-json",
        action="store_true",
        help="略過 player-clips.json，僅同步快取與資料庫",
    )
    parser.add_argument(
        "--skip-db",
        action="store_true",
        help="略過 pirates.db 備份與覆蓋，僅印出兩邊狀態比對並同步白名單 5 項",
    )
    parser.add_argument(
        "--only-caches",
        type=str,
        default=None,
        help=f"僅同步指定快取目錄（逗號分隔，可選：{', '.join(WHITELIST_CACHE_DIRS)}）",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="逐檔印出新增、覆蓋與攔截明細",
    )
    parser.add_argument(
        "--push-state",
        action="store_true",
        help="當 pirates.db 有更新且非 --dry-run 時，自動透過 state_store.py push 同步快照至 GitHub Releases",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI 進入點。"""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        cache_names = parse_only_caches(args.only_caches)
        local_root = Path(args.local_root).resolve()
        db_backup_dir = (
            Path(args.db_backup_dir)
            if args.db_backup_dir is not None
            else (local_root / DEFAULT_DB_BACKUP_REL_DIR)
        )
        report = run_sync(
            drive_data_dir=Path(args.drive_data_dir),
            local_root=local_root,
            db_backup_dir=db_backup_dir,
            dry_run=bool(args.dry_run),
            skip_clips_json=bool(args.skip_clips_json),
            skip_db=bool(args.skip_db),
            cache_names=cache_names,
            verbose=bool(args.verbose),
        )
    except (FileNotFoundError, ValueError, OSError, RuntimeError) as exc:
        print(f"[錯誤] 同步失敗：{exc}", file=sys.stderr)
        return 1

    print(format_sync_report(report, verbose=bool(args.verbose)))

    db_res: DbSyncResult = report["db_result"]
    if db_res.status == "skipped_invalid":
        return 2
    if args.push_state and not args.dry_run and db_res.status in ("updated", "added"):
        from scripts.state_store import StateStoreError, push_state_assets

        try:
            push_res = push_state_assets(
                local_root,
                assets=("db",),
                source="local:sync-colab",
            )
            print(f"[ADR-01] 已同步快照至 GitHub Releases：revision={push_res.get('revision')} status={push_res.get('status')}")
        except StateStoreError as exc:
            print(f"[錯誤] 推送狀態快照失敗：{exc}", file=sys.stderr)
            return exc.exit_code
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
