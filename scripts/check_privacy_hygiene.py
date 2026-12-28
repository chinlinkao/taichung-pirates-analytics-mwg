"""未成年球員隱私與 Git 追蹤衛生強制稽核腳本 (scripts/check_privacy_hygiene.py)。

檢查項目：
1. `git ls-files` 黑名單斷言：嚴禁私有切片總表、本機真名覆寫檔、快取與成片目錄進入 Git 追蹤。
2. 公開產物內容掃描：嚴禁出現本機／雲端內部路徑、drive_file_id、教練拋打紀錄。
3. 動態反向掃描：若本機存在 `config/roster_mapping.local.yaml`，斷言其中真實姓名零命中公開產物。
4. 公開索引雙層體積閘道：`web/public/data/highlights_index.json`
   - 黃燈警示（不中斷）：未壓縮 `> 1,024 KB` 或 gzip `> 180 KB`
   - 紅燈硬上限（Exit 1）：未壓縮 `> 2,048 KB` 或 gzip `> 300 KB`
"""

from __future__ import annotations

import argparse
import gzip
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.player_reel.roster import DEFAULT_LOCAL_ROSTER_PATH, extract_local_real_names

WARN_HIGHLIGHTS_INDEX_BYTES = 1024 * 1024        # 1,024 KB 黃燈
WARN_HIGHLIGHTS_INDEX_GZIP_BYTES = 180 * 1024    # 180 KB gzip 黃燈
MAX_HIGHLIGHTS_INDEX_BYTES = 2 * 1024 * 1024     # 2,048 KB 紅燈硬上限
MAX_HIGHLIGHTS_INDEX_GZIP_BYTES = 300 * 1024     # 300 KB gzip 紅燈硬上限

FORBIDDEN_GIT_EXACT = (
    "data/private_clip_catalog.json",
    "config/roster_mapping.local.yaml",
    "data/pirates.db",
    "data/pirates.db-wal",
    "data/pirates.db-shm",
    "data/segment_durations_manifest.json",
)
FORBIDDEN_GIT_PREFIXES = (
    "outputs/reels/",
    ".cache/player_reel/",
)

FORBIDDEN_SUBSTRINGS_CASE_INSENSITIVE = (
    "g:\\",
    "g:/",
    "c:\\",
    "c:/",
    "gdrive:",
    "drive_file_id",
    "coach_pitch_888",
    "教練拋打",
)

DEFAULT_PUBLIC_FILES = (
    "web/public/data/highlights_index.json",
    "data/segment_durations_manifest.json",
    "data/pipeline_state.json",
    "config/roster_mapping.yaml",
    "config/player_reels.yaml",
    "config/baserunning_compilations.json",
    "data/yt_chapter_backfill_state.json",
)

_HIGHLIGHTS_SHARD_NAME_RE = re.compile(r"^highlights_\d{4}\.json$")


def _is_highlights_size_gated(filename: str) -> bool:
    return filename in ("highlights_index.json", "highlights_meta.json") or bool(
        _HIGHLIGHTS_SHARD_NAME_RE.fullmatch(filename)
    )


def _discover_default_public_files(root: Path) -> list[Path]:
    targets = [root / rel for rel in DEFAULT_PUBLIC_FILES]
    data_dir = root / "web/public/data"
    if data_dir.is_dir():
        meta_path = data_dir / "highlights_meta.json"
        if meta_path.is_file():
            targets.append(meta_path)
        for p in sorted(data_dir.iterdir()):
            if p.is_file() and _HIGHLIGHTS_SHARD_NAME_RE.fullmatch(p.name):
                targets.append(p)
    return targets


def _check_git_ls_files(repo_root: Path) -> list[str]:
    """檢查 git ls-files 是否意外追蹤任何私有檔案。"""
    violations: list[str] = []
    if not (repo_root / ".git").exists():
        return violations
    res = subprocess.run(
        ["git", "ls-files"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=30,
    )
    if res.returncode != 0:
        return violations

    for raw_line in res.stdout.splitlines():
        tracked = raw_line.strip().replace("\\", "/")
        if not tracked:
            continue
        if tracked in FORBIDDEN_GIT_EXACT or any(
            tracked.startswith(prefix) for prefix in FORBIDDEN_GIT_PREFIXES
        ):
            violations.append(f"[GIT_TRACKED_FORBIDDEN] 私有檔案不可進入 Git 追蹤：{tracked}")
    return violations


def scan_public_files(
    repo_root: Path,
    public_files: Iterable[Path],
    *,
    local_roster_path: Optional[Path] = None,
    max_index_bytes: int = MAX_HIGHLIGHTS_INDEX_BYTES,
    max_index_gzip_bytes: int = MAX_HIGHLIGHTS_INDEX_GZIP_BYTES,
    warn_index_bytes: int = WARN_HIGHLIGHTS_INDEX_BYTES,
    warn_index_gzip_bytes: int = WARN_HIGHLIGHTS_INDEX_GZIP_BYTES,
    warnings_out: Optional[list[str]] = None,
) -> list[str]:
    """掃描公開產物之禁用字串、本機真名與索引雙層體積閘道，回傳紅燈違規訊息清單。"""
    violations: list[str] = []
    real_names: set[str] = set()
    if local_roster_path is not None and local_roster_path.exists():
        real_names = extract_local_real_names(local_roster_path)

    for path in public_files:
        if not path.exists():
            continue
        rel_label = str(path)
        try:
            rel_label = str(path.resolve().relative_to(repo_root.resolve())).replace("\\", "/")
        except ValueError:
            pass

        if _is_highlights_size_gated(path.name):
            raw_bytes = path.read_bytes()
            size_bytes = len(raw_bytes)
            gzip_bytes = len(gzip.compress(raw_bytes, compresslevel=6))

            if size_bytes > max_index_bytes:
                violations.append(
                    f"[SIZE_LIMIT_EXCEEDED] {rel_label} 體積 {size_bytes / 1024:.2f} KB > "
                    f"紅燈上限 {max_index_bytes / 1024:.0f} KB"
                )
            elif size_bytes > warn_index_bytes and warnings_out is not None:
                warnings_out.append(
                    f"[SIZE_WARN] {rel_label} 體積 {size_bytes / 1024:.2f} KB > "
                    f"黃燈門檻 {warn_index_bytes / 1024:.0f} KB（建議規劃 Phase 3 按球季分片）"
                )

            if gzip_bytes > max_index_gzip_bytes:
                violations.append(
                    f"[GZIP_SIZE_LIMIT_EXCEEDED] {rel_label} gzip 體積 {gzip_bytes / 1024:.2f} KB > "
                    f"紅燈上限 {max_index_gzip_bytes / 1024:.0f} KB"
                )
            elif gzip_bytes > warn_index_gzip_bytes and warnings_out is not None:
                warnings_out.append(
                    f"[GZIP_SIZE_WARN] {rel_label} gzip 體積 {gzip_bytes / 1024:.2f} KB > "
                    f"黃燈門檻 {warn_index_gzip_bytes / 1024:.0f} KB（建議規劃 Phase 3 按球季分片）"
                )

        content = path.read_text(encoding="utf-8-sig", errors="replace")
        content_lower = content.lower()
        for token in FORBIDDEN_SUBSTRINGS_CASE_INSENSITIVE:
            if token.lower() in content_lower:
                violations.append(
                    f"[FORBIDDEN_CONTENT] {rel_label} 包含禁止字串：{token!r}"
                )

        for rname in sorted(real_names):
            if rname in content:
                # 不直接將真實姓名印於公開 CI 日誌，僅輸出長度與檔案路徑提示
                violations.append(
                    f"[REAL_NAME_LEAK] {rel_label} 偵測到本機私用名冊真名洩漏（字長={len(rname)}）"
                )

    return violations


def scan_sqlite_real_names(
    repo_root: Path,
    db_path: Path,
    *,
    local_roster_path: Optional[Path] = None,
) -> list[str]:
    """結構化掃描 SQLite 使用者表文字欄位是否洩漏本機真名（不對二進位檔做純文字禁詞掃描）。"""
    violations: list[str] = []
    if not db_path.is_file() or local_roster_path is None or not local_roster_path.exists():
        return violations
    real_names = sorted(extract_local_real_names(local_roster_path))
    if not real_names:
        return violations

    rel_label = str(db_path)
    try:
        rel_label = str(db_path.resolve().relative_to(repo_root.resolve())).replace("\\", "/")
    except ValueError:
        pass

    seen: set[tuple[str, str, int]] = set()
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        conn.execute("PRAGMA foreign_keys = ON;")
        tables = [
            str(r[0])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        for table in tables:
            quoted_tbl = '"' + table.replace('"', '""') + '"'
            col_names = [str(r[1]) for r in conn.execute(f"PRAGMA table_info({quoted_tbl})").fetchall()]
            if not col_names:
                continue
            for row in conn.execute(f"SELECT * FROM {quoted_tbl}"):
                for col, val in zip(col_names, row):
                    if not isinstance(val, str) or not val:
                        continue
                    for rname in real_names:
                        if rname in val:
                            dedup_key = (table, col, len(rname))
                            if dedup_key not in seen:
                                seen.add(dedup_key)
                                violations.append(
                                    f"[REAL_NAME_LEAK] {rel_label} ({table}.{col}) 偵測到本機私用名冊真名洩漏（字長={len(rname)}）"
                                )
    except sqlite3.Error as exc:
        violations.append(f"[SQLITE_SCAN_ERROR] {rel_label} 結構化隱私掃描失敗：{exc}")
    finally:
        if conn is not None:
            conn.close()
    return violations


def run_privacy_audit(
    *,
    repo_root: Path = Path("."),
    local_roster_path: Optional[Path] = DEFAULT_LOCAL_ROSTER_PATH,
    public_files: Optional[list[Path]] = None,
    db_path: Optional[Path] = None,
    check_git: bool = True,
    warnings_out: Optional[list[str]] = None,
    max_index_bytes: int = MAX_HIGHLIGHTS_INDEX_BYTES,
    max_index_gzip_bytes: int = MAX_HIGHLIGHTS_INDEX_GZIP_BYTES,
    warn_index_bytes: int = WARN_HIGHLIGHTS_INDEX_BYTES,
    warn_index_gzip_bytes: int = WARN_HIGHLIGHTS_INDEX_GZIP_BYTES,
) -> list[str]:
    """執行完整隱私與 Git 衛生稽核。"""
    root = Path(repo_root)
    targets = (
        [Path(p) for p in public_files]
        if public_files is not None
        else _discover_default_public_files(root)
    )
    violations: list[str] = []
    if check_git:
        violations.extend(_check_git_ls_files(root))
    violations.extend(
        scan_public_files(
            root,
            targets,
            local_roster_path=local_roster_path,
            max_index_bytes=max_index_bytes,
            max_index_gzip_bytes=max_index_gzip_bytes,
            warn_index_bytes=warn_index_bytes,
            warn_index_gzip_bytes=warn_index_gzip_bytes,
            warnings_out=warnings_out,
        )
    )
    # 僅在顯式傳入 db_path 或預設全庫稽核模式（未指定 public_files）時掃描 SQLite
    target_db: Optional[Path] = None
    if db_path is not None:
        target_db = Path(db_path)
    elif public_files is None:
        target_db = root / "data" / "pirates.db"
    if target_db is not None:
        violations.extend(
            scan_sqlite_real_names(
                root,
                target_db,
                local_roster_path=local_roster_path,
            )
        )
    return violations


def main() -> int:
    parser = argparse.ArgumentParser(description="執行未成年球員隱私與 Git 追蹤衛生稽核")
    parser.add_argument("--repo-root", type=str, default=".")
    parser.add_argument("--local-roster", type=str, default=str(DEFAULT_LOCAL_ROSTER_PATH))
    parser.add_argument("--public-files", nargs="*", default=None)
    parser.add_argument("--no-git-check", action="store_true")
    args = parser.parse_args()

    pub_paths = [Path(p) for p in args.public_files] if args.public_files is not None else None
    warnings: list[str] = []
    violations = run_privacy_audit(
        repo_root=Path(args.repo_root),
        local_roster_path=Path(args.local_roster) if args.local_roster else None,
        public_files=pub_paths,
        check_git=not args.no_git_check,
        warnings_out=warnings,
    )
    for w in warnings:
        print(f"::warning::{w}", flush=True)
    if violations:
        print(f"隱私衛生稽核失敗，共發現 {len(violations)} 項違規：", file=sys.stderr)
        for v in violations:
            print(f"  ✗ {v}", file=sys.stderr)
        return 1

    print("隱私衛生稽核通過：無私有檔案被追蹤、公開產物零禁詞／零真名洩漏且索引體積合規。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
