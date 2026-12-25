"""台中小海盜棒球數據庫 — GitHub Releases 狀態快照存儲引擎 (scripts/state_store.py)。

ADR-01 設計原則：
1. 100% Python 3.11+ 標準庫（零第三方套件依賴），可在 CI `pip install` 之前或最小環境執行。
2. Copy-on-Write 不可變版本化檔名（`pirates-r000001-a1b2c3d4.db.gz`）＋ Git 輕量指標檔
   `data/pipeline_state.json`，零空窗期發布。
3. SQLite 上傳前強制透過 `sqlite3.Connection.backup()` 收斂 WAL 並通過
   `integrity_check` 與 `foreign_key_check`。
4. 嚴禁使用 `conn.iterdump()` 計算內容指紋；動態依 `PRAGMA foreign_key_list` 保留被引用之鍵
   （例如 `matches.id`），排除未被引用之葉節點表純代理主鍵 `id`。
5. 文字型 JSON 資產（`durations`）一律正規化為 UTF-8 `LF` bytes 計算雜湊與壓縮，
   且內容指紋排除頂層 `updated_at`。
6. `Authorization` Header 僅掛載於單次 `Request`，跨 `netloc` 轉址時同步剝離
   `headers` 與 `unredirected_hdrs` 中的 `Authorization`。
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import hashlib
import io
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Literal, Sequence

AssetKey = Literal["db", "durations"]

SCHEMA_VERSION = "1.0"
DEFAULT_REPO = "chinlinkao/taichung-pirates-analytics-mwg"
DEFAULT_RELEASE_TAG = "data-latest"
STATE_POINTER_PATH = Path("data/pipeline_state.json")
KEEP_VERSIONS_PER_ASSET = 5
PRUNE_GRACE_SECONDS = 30 * 60  # 30 分鐘上傳寬限期，防止誤刪並行上傳中或尚未 commit 指標之資產
TAIPEI_TZ = dt.timezone(dt.timedelta(hours=8))

ASSET_SPECS: dict[AssetKey, dict[str, str]] = {
    "db": {
        "local_path": "data/pirates.db",
        "prefix": "pirates",
        "ext": ".db",
        "kind": "sqlite",
    },
    "durations": {
        "local_path": "data/segment_durations_manifest.json",
        "prefix": "segment_durations",
        "ext": ".json",
        "kind": "json",
    },
}

PREFIX_TO_ASSET_KEY: dict[str, AssetKey] = {
    spec["prefix"]: key for key, spec in ASSET_SPECS.items()
}

ASSET_NAME_RE = re.compile(
    r"^(?P<prefix>pirates|segment_durations)-r(?P<rev>\d+)-(?P<sha8>[0-9a-fA-F]{8})(?P<ext>\.db|\.json)\.gz$"
)

RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})
REPLACE_BACKOFF_SECONDS = (0.2, 0.4, 0.8, 1.6, 1.6)
DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:")


# ---------------------------------------------------------------------------
# 例外類別與標準退出碼
# ---------------------------------------------------------------------------


class StateStoreError(Exception):
    """狀態存儲引擎基底例外，夾帶標準 CLI 退出碼。"""

    exit_code: int = 2

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


class StatePointerMissingError(StateStoreError):
    """指標檔缺失或格式毀損（Exit 2）。"""

    exit_code = 2


class StateConfigError(StateStoreError):
    """參數或路徑設定不合法（Exit 2）。"""

    exit_code = 2


class StateIntegrityError(StateStoreError):
    """完整性驗證失敗、SQLite 損毀或驟降保護觸發（Exit 3）。"""

    exit_code = 3


class StateAuthError(StateStoreError):
    """憑證缺失或權限不足（HTTP 401/403，Exit 4）。"""

    exit_code = 4


class StateConflictError(StateStoreError):
    """樂觀併發衝突：遠端 main 分支指標存在更高 revision（Exit 5）。"""

    exit_code = 5


class StateNetworkError(StateStoreError):
    """外部網路或 GitHub API 重試耗盡（Exit 6）。"""

    exit_code = 6


# ---------------------------------------------------------------------------
# 通用輔助函式
# ---------------------------------------------------------------------------


def _redact_token(message: str, token: str | None = None) -> str:
    """遮蔽錯誤訊息中可能出現的 Token，避免憑證外洩。"""
    text = str(message)
    if token:
        text = text.replace(token, "***")
    text = re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]+", r"\1***", text)
    text = re.sub(r"(?i)(token\s+)[A-Za-z0-9._\-]+", r"\1***", text)
    return text


def _warn(message: str, warnings_out: list[str] | None = None) -> None:
    """輸出 GitHub Actions 相容警告並收集至清單。"""
    print(f"::warning::{message}", file=sys.stderr, flush=True)
    if warnings_out is not None:
        warnings_out.append(message)


def _now_utc(now_utc: dt.datetime | None = None) -> dt.datetime:
    if now_utc is None:
        return dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=dt.timezone.utc)
    return now_utc.astimezone(dt.timezone.utc)


def _format_taipei_iso(now_utc: dt.datetime | None = None) -> str:
    return _now_utc(now_utc).astimezone(TAIPEI_TZ).isoformat(timespec="seconds")


def _parse_iso_utc(raw: str | None) -> dt.datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _parse_dotenv_tokens(dotenv_path: Path) -> dict[str, str]:
    """簡易讀取 `.env` 內的 GitHub Token 變數（不依賴 python-dotenv）。"""
    result: dict[str, str] = {}
    if not dotenv_path.is_file():
        return result
    try:
        content = dotenv_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return result
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key not in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT"):
            continue
        val = value.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if val:
            result[key] = val
    return result


def resolve_token(
    cli_token: str | None = None,
    repo_root: Path | None = None,
    *,
    require: bool = False,
) -> str | None:
    """依序解析 Token：CLI > 環境變數 > .env > gh auth token CLI fallback。"""
    if cli_token and cli_token.strip():
        return cli_token.strip()

    for env_key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT"):
        val = os.environ.get(env_key, "").strip()
        if val:
            return val

    if repo_root is not None:
        dotenv_vals = _parse_dotenv_tokens(Path(repo_root) / ".env")
        for env_key in ("GITHUB_TOKEN", "GH_TOKEN", "GITHUB_PAT"):
            val = dotenv_vals.get(env_key, "").strip()
            if val:
                return val

    try:
        proc = subprocess.run(
            ["gh", "auth", "token"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if proc.returncode == 0:
            val = proc.stdout.strip()
            if val:
                return val
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        pass

    if require:
        raise StateAuthError(
            "找不到可用的 GitHub 憑證；請設定 GITHUB_TOKEN / GH_TOKEN / GITHUB_PAT 或執行 `gh auth login`。"
        )
    return None


def resolve_repo(cli_repo: str | None = None, state_data: dict[str, Any] | None = None) -> str:
    """解析目標 GitHub repository（owner/name）。"""
    if cli_repo and cli_repo.strip():
        return cli_repo.strip()
    env_repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    if env_repo:
        return env_repo
    if isinstance(state_data, dict):
        state_repo = str(state_data.get("repository", "")).strip()
        if state_repo:
            return state_repo
    return DEFAULT_REPO


def validate_asset_keys(assets: Sequence[str] | str) -> list[AssetKey]:
    """驗證並正規化資產鍵名清單（僅允許白名單 db / durations）。"""
    raw_items: list[str]
    if isinstance(assets, str):
        raw_items = [item.strip() for item in assets.split(",") if item.strip()]
    else:
        raw_items = [str(item).strip() for item in assets if str(item).strip()]
    if not raw_items:
        raise StateConfigError("至少須指定一個資產鍵名（db 或 durations）。")

    keys: list[AssetKey] = []
    for item in raw_items:
        if item not in ASSET_SPECS:
            raise StateConfigError(
                f"不支援的資產鍵名：{item!r}（僅允許：{', '.join(ASSET_SPECS.keys())}）。"
            )
        key: AssetKey = item  # type: ignore[assignment]
        if key not in keys:
            keys.append(key)
    return keys


def validate_relative_local_path(repo_root: Path, rel_path: str) -> Path:
    """驗證指標檔內之 `local_path` 為安全的相對 POSIX 路徑，防止 Path Traversal。"""
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise StateConfigError(f"無效的 local_path：{rel_path!r}")
    normalized = rel_path.replace("\\", "/").strip()
    if normalized.startswith("/") or DRIVE_PREFIX_RE.match(normalized):
        raise StateConfigError(f"local_path 禁止使用絕對路徑：{rel_path!r}")
    parts = Path(normalized).parts
    if any(p == ".." for p in parts):
        raise StateConfigError(f"local_path 禁止包含 '..'：{rel_path!r}")
    root_resolved = Path(repo_root).resolve()
    target_resolved = (root_resolved / normalized).resolve()
    try:
        target_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise StateConfigError(f"local_path 超出專案根目錄：{rel_path!r}") from exc
    return target_resolved


def build_asset_name(asset_key: AssetKey, revision: int, raw_sha256: str) -> str:
    """組裝不可變版本化資產檔名：`{prefix}-r{rev:06d}-{sha8}{ext}.gz`。"""
    spec = ASSET_SPECS[asset_key]
    return f"{spec['prefix']}-r{revision:06d}-{raw_sha256[:8]}{spec['ext']}.gz"


def parse_asset_name(asset_name: str) -> tuple[AssetKey, int, str] | None:
    """解析版本化資產檔名，回傳 `(asset_key, revision, sha8)` 或 `None`。"""
    match = ASSET_NAME_RE.fullmatch(asset_name)
    if not match:
        return None
    prefix = match.group("prefix")
    ext = match.group("ext")
    asset_key = PREFIX_TO_ASSET_KEY.get(prefix)
    if asset_key is None or ASSET_SPECS[asset_key]["ext"] != ext:
        return None
    return asset_key, int(match.group("rev")), match.group("sha8").lower()


def _atomic_replace_file(src_tmp: Path, dst_path: Path) -> None:
    """原子替換目標檔案（Windows 遇 OneDrive/檔案鎖 PermissionError 最多重試 5 次）。"""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    sibling_tmp: Path | None = None
    last_err: OSError | None = None

    for attempt in range(len(REPLACE_BACKOFF_SECONDS) + 1):
        try:
            candidate = sibling_tmp if sibling_tmp is not None else src_tmp
            os.replace(candidate, dst_path)
            return
        except OSError as exc:
            last_err = exc
            # 跨磁碟無法直接 os.replace 時，先複製到目標同目錄暫存檔再替換
            if sibling_tmp is None and (
                getattr(exc, "errno", None) == 18 or "different disk" in str(exc).lower()
            ):
                fd, tmp_name = tempfile.mkstemp(
                    prefix=f".{dst_path.name}.",
                    suffix=".tmp",
                    dir=str(dst_path.parent),
                )
                os.close(fd)
                sibling_tmp = Path(tmp_name)
                shutil.copyfile(src_tmp, sibling_tmp)
                continue
            if attempt >= len(REPLACE_BACKOFF_SECONDS):
                break
            time.sleep(REPLACE_BACKOFF_SECONDS[attempt])

    if sibling_tmp is not None and sibling_tmp.exists():
        try:
            sibling_tmp.unlink()
        except OSError:
            pass
    raise StateStoreError(
        f"原子寫入檔案失敗（{dst_path}）：{last_err}",
        exit_code=3,
    ) from last_err


def _remove_sqlite_sidecars(db_path: Path) -> None:
    """移除目標 SQLite 旁殘留之 `-wal` / `-shm` 側車檔，防止覆寫後狀態錯亂。"""
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            for attempt in range(len(REPLACE_BACKOFF_SECONDS) + 1):
                try:
                    sidecar.unlink()
                    break
                except OSError:
                    if attempt >= len(REPLACE_BACKOFF_SECONDS):
                        break
                    time.sleep(REPLACE_BACKOFF_SECONDS[attempt])


def _write_json_atomic_lf(path: Path, payload: dict[str, Any]) -> None:
    """以 UTF-8 LF 確定性格式原子寫入指標檔。"""
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    data = text.replace("\r\n", "\n").encode("utf-8")
    tmp_dir = Path(tempfile.mkdtemp(prefix="state_ptr_"))
    try:
        tmp_file = tmp_dir / path.name
        tmp_file.write_bytes(data)
        _atomic_replace_file(tmp_file, path)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def load_state_pointer(
    repo_root: Path,
    state_path: Path | None = None,
    *,
    required: bool = True,
) -> dict[str, Any] | None:
    """讀取並驗證 `data/pipeline_state.json`。"""
    path = Path(state_path) if state_path is not None else Path(repo_root) / STATE_POINTER_PATH
    if not path.is_file():
        if required:
            raise StatePointerMissingError(f"找不到狀態指標檔：{path}")
        return None
    try:
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError) as exc:
        raise StatePointerMissingError(f"狀態指標檔格式毀損（{path}）：{exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("assets"), dict):
        raise StatePointerMissingError(f"狀態指標檔結構無效（缺少 assets 物件）：{path}")
    return data


# ---------------------------------------------------------------------------
# SQLite 快照驗證與非 iterdump 確定性內容指紋 (P0-1)
# ---------------------------------------------------------------------------


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _json_safe_cell(value: Any) -> Any:
    if isinstance(value, (bytes, bytearray, memoryview)):
        return {"__bytes_b64__": base64.b64encode(bytes(value)).decode("ascii")}
    return value


def _collect_sqlite_meta(conn: sqlite3.Connection) -> dict[str, int]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        )
    ]
    table_set = set(tables)

    def _count(tbl: str) -> int:
        if tbl not in table_set:
            return 0
        row = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(tbl)}").fetchone()
        return int(row[0]) if row else 0

    return {
        "schema_tables": len(tables),
        "matches_count": _count("matches"),
        "players_count": _count("players"),
        "clips_count": _count("player_video_clips"),
    }


def create_verified_sqlite_snapshot(src_db: Path, dst_db: Path) -> dict[str, int]:
    """使用 `sqlite3.Connection.backup()` 建立一致性快照並完成完整性／外鍵驗證。"""
    src_path = Path(src_db)
    dst_path = Path(dst_db)
    if not src_path.is_file():
        raise StateIntegrityError(f"SQLite 來源資料庫不存在：{src_path}")

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    if dst_path.exists():
        dst_path.unlink()

    src_conn: sqlite3.Connection | None = None
    dst_conn: sqlite3.Connection | None = None
    try:
        src_conn = sqlite3.connect(str(src_path))
        dst_conn = sqlite3.connect(str(dst_path))
        src_conn.backup(dst_conn)
        dst_conn.commit()
    except sqlite3.DatabaseError as exc:
        raise StateIntegrityError(f"SQLite 備份快照失敗（{src_path}）：{exc}") from exc
    finally:
        if dst_conn is not None:
            dst_conn.close()
        if src_conn is not None:
            src_conn.close()

    verify_conn: sqlite3.Connection | None = None
    try:
        verify_conn = sqlite3.connect(str(dst_path))
        verify_conn.execute("PRAGMA foreign_keys = ON;")
        integrity_rows = verify_conn.execute("PRAGMA integrity_check;").fetchall()
        if integrity_rows != [("ok",)]:
            raise StateIntegrityError(f"SQLite integrity_check 失敗：{integrity_rows[:5]}")
        fk_rows = verify_conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_rows:
            raise StateIntegrityError(f"SQLite foreign_key_check 失敗（{len(fk_rows)} 筆）：{fk_rows[:3]}")
        return _collect_sqlite_meta(verify_conn)
    except sqlite3.DatabaseError as exc:
        raise StateIntegrityError(f"SQLite 完整性驗證失敗（{dst_path}）：{exc}") from exc
    finally:
        if verify_conn is not None:
            verify_conn.close()


def verify_sqlite_quick(db_path: Path) -> None:
    """以唯讀 URI 執行 `PRAGMA quick_check`（用於 pull 後原子替換前快速驗收）。"""
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        rows = conn.execute("PRAGMA quick_check;").fetchall()
        if rows != [("ok",)]:
            raise StateIntegrityError(f"SQLite quick_check 失敗：{rows[:5]}")
    except sqlite3.DatabaseError as exc:
        raise StateIntegrityError(f"SQLite 檔案無法開啟或已損毀（{db_path}）：{exc}") from exc
    finally:
        if conn is not None:
            conn.close()


def compute_sqlite_content_fingerprint(db_path: Path) -> str:
    """計算確定性 SQLite 業務內容指紋（禁用 `conn.iterdump()`）。

    - 使用 `Path.resolve().as_uri()` 確保 Windows 中文路徑可正確開啟唯讀連線。
    - 動態讀取 `PRAGMA foreign_key_list` 辨識被外鍵引用之主鍵（如 `matches.id`）。
    - 僅排除「未被任何外鍵引用且唯一主鍵為 `id`」之明細表流水號欄位 `id`。
    - 將各表 DDL 與排序後業務列逐筆序列化後計算 SHA-256。
    """
    uri = f"{Path(db_path).resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        tables = conn.execute(
            "SELECT name, sql FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' "
            "ORDER BY name"
        ).fetchall()

        table_cols: dict[str, list[str]] = {}
        table_pks: dict[str, list[str]] = {}
        for tbl_name, _ddl in tables:
            info_rows = conn.execute(f"PRAGMA table_info({_quote_ident(tbl_name)})").fetchall()
            table_cols[tbl_name] = [str(r[1]) for r in info_rows]
            pk_sorted = sorted((r for r in info_rows if int(r[5]) > 0), key=lambda r: int(r[5]))
            table_pks[tbl_name] = [str(r[1]) for r in pk_sorted]

        referenced_cols: dict[str, set[str]] = {}
        for tbl_name, _ddl in tables:
            for fk in conn.execute(f"PRAGMA foreign_key_list({_quote_ident(tbl_name)})").fetchall():
                ref_table = str(fk[2])
                ref_col = fk[4]
                if ref_col is None:
                    referenced_cols.setdefault(ref_table, set()).update(table_pks.get(ref_table, []))
                else:
                    referenced_cols.setdefault(ref_table, set()).add(str(ref_col))

        hasher = hashlib.sha256()
        for tbl_name, ddl in tables:
            all_cols = table_cols[tbl_name]
            pk_cols = table_pks[tbl_name]
            ref_set = referenced_cols.get(tbl_name, set())

            if pk_cols == ["id"] and "id" not in ref_set:
                selected_cols = [c for c in all_cols if c != "id"]
            else:
                selected_cols = list(all_cols)

            header = f"TABLE:{tbl_name}\nDDL:{ddl or ''}\nCOLS:{','.join(selected_cols)}\n"
            hasher.update(header.encode("utf-8"))

            if not selected_cols:
                cnt_row = conn.execute(f"SELECT COUNT(*) FROM {_quote_ident(tbl_name)}").fetchone()
                cnt = int(cnt_row[0]) if cnt_row else 0
                hasher.update(f"COUNT:{cnt}\n".encode("utf-8"))
                continue

            quoted_cols = ", ".join(_quote_ident(c) for c in selected_cols)
            query = f"SELECT {quoted_cols} FROM {_quote_ident(tbl_name)} ORDER BY {quoted_cols}"
            for row in conn.execute(query):
                safe_row = [_json_safe_cell(v) for v in row]
                encoded = json.dumps(safe_row, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                hasher.update(encoded)
                hasher.update(b"\n")

        return hasher.hexdigest()
    except sqlite3.DatabaseError as exc:
        raise StateIntegrityError(f"計算 SQLite 內容指紋失敗（{db_path}）：{exc}") from exc
    finally:
        if conn is not None:
            conn.close()


# ---------------------------------------------------------------------------
# JSON LF 正規化、指紋與確定性 gzip (P0-5)
# ---------------------------------------------------------------------------


def normalize_json_lf_bytes(raw: bytes) -> bytes:
    """將 JSON bytes 正規化為 UTF-8 LF，並驗證為合法 JSON。"""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise StateIntegrityError(f"JSON 檔案 UTF-8 解碼失敗：{exc}") from exc
    text_lf = text.replace("\r\n", "\n").replace("\r", "\n")
    try:
        json.loads(text_lf)
    except json.JSONDecodeError as exc:
        raise StateIntegrityError(f"JSON 格式不合法：{exc}") from exc
    return text_lf.encode("utf-8")


def compute_json_content_fingerprint(
    json_bytes_lf: bytes,
    *,
    ignore_top_keys: Sequence[str] = ("updated_at",),
) -> str:
    """對已正規化為 UTF-8 LF 之 JSON 內容排除指定頂層時間戳，計算 canonical SHA-256。"""
    try:
        parsed = json.loads(json_bytes_lf.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise StateIntegrityError(f"計算 JSON 內容指紋失敗：{exc}") from exc
    if isinstance(parsed, dict) and ignore_top_keys:
        parsed = {k: v for k, v in parsed.items() if k not in ignore_top_keys}
    canonical = json.dumps(parsed, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return _sha256_bytes(canonical.encode("utf-8"))


def gzip_compress_deterministic(raw_bytes: bytes, compresslevel: int = 6) -> bytes:
    """以 `mtime=0` 與空檔名進行確定性 gzip 壓縮。"""
    buf = io.BytesIO()
    with gzip.GzipFile(
        filename="",
        mode="wb",
        fileobj=buf,
        compresslevel=compresslevel,
        mtime=0,
    ) as gz:
        gz.write(raw_bytes)
    return buf.getvalue()


def _gzip_decompress_to_file(gz_path: Path, dst_path: Path) -> None:
    """解壓 gzip 檔案至目標暫存路徑。"""
    try:
        with gzip.open(gz_path, "rb") as src, dst_path.open("wb") as dst:
            shutil.copyfileobj(src, dst, length=1024 * 1024)
    except (OSError, EOFError, gzip.BadGzipFile) as exc:
        raise StateIntegrityError(f"gzip 解壓失敗（{gz_path}）：{exc}") from exc


# ---------------------------------------------------------------------------
# GitHub Releases HTTP 客戶端與安全轉址處理 (P1-2)
# ---------------------------------------------------------------------------


class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """跨網域（`netloc`）302 轉址時同時剝離 `headers` 與 `unredirected_hdrs` 之 Authorization。"""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is None:
            return None
        old_host = urllib.parse.urlparse(req.full_url).netloc.lower()
        new_host = urllib.parse.urlparse(newurl).netloc.lower()
        if old_host != new_host:
            for hdr_map in (new_req.headers, new_req.unredirected_hdrs):
                to_drop = [k for k in list(hdr_map.keys()) if k.lower() == "authorization"]
                for k in to_drop:
                    del hdr_map[k]
        return new_req


def _parse_retry_after(headers: Any) -> float | None:
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


class GitHubReleaseClient:
    """純標準庫 GitHub Releases API 客戶端（零第三方依賴）。"""

    def __init__(
        self,
        repo: str,
        token: str | None = None,
        *,
        opener: urllib.request.OpenerDirector | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        timeout: float = 60.0,
        max_retries: int = 4,
        warnings_out: list[str] | None = None,
    ) -> None:
        self.repo = repo
        self.token = token
        self.opener = opener or urllib.request.build_opener(SafeRedirectHandler())
        self.sleep_fn = sleep_fn
        self.timeout = timeout
        self.max_retries = max_retries
        self.warnings_out = warnings_out
        self.rate_limit_remaining: int | None = None
        self._rate_limit_warned = False

    def _build_headers(
        self,
        *,
        accept: str = "application/vnd.github+json",
        content_type: str | None = None,
        content_length: int | None = None,
        use_auth: bool = True,
    ) -> dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": "taichung-pirates-state-store/1.0",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if content_type:
            headers["Content-Type"] = content_type
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        if use_auth and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    def _record_rate_limit(self, headers: Any) -> None:
        if headers is None:
            return
        raw = headers.get("X-RateLimit-Remaining")
        if raw is None:
            return
        try:
            rem = int(raw)
        except ValueError:
            return
        self.rate_limit_remaining = rem
        if rem < 100 and not self._rate_limit_warned:
            self._rate_limit_warned = True
            _warn(f"GitHub API 剩餘配額偏低（X-RateLimit-Remaining={rem}）", self.warnings_out)

    def _execute_request(
        self,
        url: str,
        *,
        method: str = "GET",
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        allow_statuses: Sequence[int] = (),
        timeout: float | None = None,
    ) -> tuple[int, bytes, Any]:
        req_timeout = self.timeout if timeout is None else timeout
        last_error_msg = ""

        for attempt in range(self.max_retries + 1):
            req = urllib.request.Request(
                url,
                data=data,
                headers=dict(headers or {}),
                method=method,
            )
            try:
                with self.opener.open(req, timeout=req_timeout) as resp:
                    status = int(resp.getcode() or 200)
                    resp_headers = resp.headers
                    self._record_rate_limit(resp_headers)
                    body = resp.read()
                    return status, body, resp_headers
            except urllib.error.HTTPError as exc:
                status = int(exc.code)
                resp_headers = exc.headers
                self._record_rate_limit(resp_headers)
                try:
                    err_body = exc.read()
                except Exception:
                    err_body = b""
                if status in allow_statuses:
                    return status, err_body, resp_headers
                if status in (401, 403):
                    msg = _redact_token(
                        f"GitHub API 憑證或權限不足（HTTP {status}）：{url}",
                        self.token,
                    )
                    raise StateAuthError(msg) from exc
                if status in RETRYABLE_HTTP_STATUS and attempt < self.max_retries:
                    retry_after = _parse_retry_after(resp_headers)
                    delay = (
                        retry_after
                        if retry_after is not None
                        else (2 ** (attempt + 1)) + random.uniform(0.0, 0.5)
                    )
                    last_error_msg = f"HTTP {status}"
                    self.sleep_fn(delay)
                    continue
                detail = _redact_token(
                    err_body.decode("utf-8", errors="replace")[:300],
                    self.token,
                )
                if status in RETRYABLE_HTTP_STATUS:
                    raise StateNetworkError(
                        _redact_token(f"GitHub API 重試耗盡（HTTP {status}）：{url}", self.token)
                    ) from exc
                raise StateNetworkError(
                    _redact_token(
                        f"GitHub API 請求失敗（HTTP {status}）：{url} — {detail}",
                        self.token,
                    )
                ) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error_msg = _redact_token(str(exc), self.token)
                if attempt < self.max_retries:
                    delay = (2 ** (attempt + 1)) + random.uniform(0.0, 0.5)
                    self.sleep_fn(delay)
                    continue
                raise StateNetworkError(
                    _redact_token(f"GitHub API 網路錯誤重試耗盡：{url} — {last_error_msg}", self.token)
                ) from exc

        raise StateNetworkError(
            _redact_token(f"GitHub API 請求失敗：{url} — {last_error_msg}", self.token)
        )

    def get_release_by_tag(self, tag: str) -> dict[str, Any] | None:
        url = f"https://api.github.com/repos/{self.repo}/releases/tags/{urllib.parse.quote(tag, safe='')}"
        status, body, _ = self._execute_request(
            url,
            headers=self._build_headers(),
            allow_statuses=(404,),
        )
        if status == 404:
            return None
        return json.loads(body.decode("utf-8"))

    def create_release(self, tag: str, name: str, body: str) -> dict[str, Any]:
        url = f"https://api.github.com/repos/{self.repo}/releases"
        payload = json.dumps(
            {
                "tag_name": tag,
                "name": name,
                "body": body,
                "draft": False,
                "prerelease": True,
                "make_latest": "false",
            },
            ensure_ascii=False,
        ).encode("utf-8")
        _, resp_body, _ = self._execute_request(
            url,
            method="POST",
            data=payload,
            headers=self._build_headers(content_type="application/json", content_length=len(payload)),
        )
        return json.loads(resp_body.decode("utf-8"))

    def list_release_assets(self, release_id: int) -> list[dict[str, Any]]:
        all_assets: list[dict[str, Any]] = []
        page = 1
        while True:
            url = (
                f"https://api.github.com/repos/{self.repo}/releases/{release_id}/assets"
                f"?per_page=100&page={page}"
            )
            _, body, _ = self._execute_request(url, headers=self._build_headers())
            batch = json.loads(body.decode("utf-8"))
            if not isinstance(batch, list):
                break
            all_assets.extend(batch)
            if len(batch) < 100:
                break
            page += 1
        return all_assets

    def delete_asset(self, asset_id: int) -> None:
        url = f"https://api.github.com/repos/{self.repo}/releases/assets/{asset_id}"
        self._execute_request(
            url,
            method="DELETE",
            headers=self._build_headers(),
            allow_statuses=(404,),
        )

    def get_remote_main_state_revision(self) -> int:
        """查詢遠端 `main` 分支之 `data/pipeline_state.json` 的 revision（404 視為 0）。"""
        url = f"https://api.github.com/repos/{self.repo}/contents/data/pipeline_state.json?ref=main"
        status, body, _ = self._execute_request(
            url,
            headers=self._build_headers(accept="application/vnd.github.raw+json"),
            allow_statuses=(404,),
        )
        if status == 404:
            return 0
        try:
            data = json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise StateNetworkError(f"遠端 main 指標檔 JSON 解析失敗：{exc}") from exc
        if isinstance(data, dict) and "content" in data and data.get("encoding") == "base64":
            decoded = base64.b64decode(data["content"])
            data = json.loads(decoded.decode("utf-8-sig"))
        if not isinstance(data, dict):
            return 0
        return int(data.get("revision", 0) or 0)

    def _reconcile_existing_asset(
        self,
        release_id: int,
        asset_name: str,
        expected_size: int,
    ) -> dict[str, Any] | None:
        """遇 422 或逾時後檢查同名資產：完整上傳則直接回傳，殘留半成品則先刪除。"""
        assets = self.list_release_assets(release_id)
        for asset in assets:
            if asset.get("name") != asset_name:
                continue
            state = str(asset.get("state", ""))
            size = int(asset.get("size", -1))
            if state == "uploaded" and size == expected_size and asset.get("id"):
                return asset
            asset_id = asset.get("id")
            if asset_id:
                self.delete_asset(int(asset_id))
        return None

    def upload_asset(
        self,
        release_id: int,
        asset_name: str,
        payload_bytes: bytes,
    ) -> dict[str, Any]:
        """上傳版本化 gzip 資產，含 422 / 殘留半成品自動清理與重試防護。"""
        encoded_name = urllib.parse.quote(asset_name, safe="")
        url = (
            f"https://uploads.github.com/repos/{self.repo}/releases/{release_id}/assets"
            f"?name={encoded_name}"
        )
        headers = self._build_headers(
            content_type="application/gzip",
            content_length=len(payload_bytes),
        )
        last_err: Exception | None = None

        for attempt in range(self.max_retries + 1):
            try:
                status, body, _ = self._execute_request(
                    url,
                    method="POST",
                    data=payload_bytes,
                    headers=headers,
                    allow_statuses=(422,),
                    timeout=180.0,
                )
            except StateNetworkError as exc:
                last_err = exc
                existing = self._reconcile_existing_asset(release_id, asset_name, len(payload_bytes))
                if existing is not None:
                    return existing
                if attempt >= self.max_retries:
                    raise
                self.sleep_fn((2 ** (attempt + 1)) + random.uniform(0.0, 0.5))
                continue

            if status == 422:
                existing = self._reconcile_existing_asset(release_id, asset_name, len(payload_bytes))
                if existing is not None:
                    return existing
                if attempt >= self.max_retries:
                    raise StateNetworkError(f"資產上傳重複（HTTP 422）且重試耗盡：{asset_name}")
                continue

            data = json.loads(body.decode("utf-8"))
            if (
                not isinstance(data, dict)
                or not data.get("id")
                or data.get("state") != "uploaded"
                or int(data.get("size", -1)) != len(payload_bytes)
            ):
                raise StateIntegrityError(
                    f"資產上傳驗收失敗（{asset_name}）：state={data.get('state')}, "
                    f"size={data.get('size')}, expected={len(payload_bytes)}"
                )
            return data

        raise StateNetworkError(f"資產上傳失敗（{asset_name}）：{last_err}")

    def download_asset(self, tag: str, asset_name: str, dst_path: Path) -> int:
        """下載資產至 `dst_path`（支援 Public 零 Token 直連與 API Auth 轉址剝離）。"""
        if self.token:
            release = self.get_release_by_tag(tag)
            if not release:
                raise StateNetworkError(f"找不到 Release tag：{tag}")
            assets = self.list_release_assets(int(release["id"]))
            matched = next((a for a in assets if a.get("name") == asset_name), None)
            if not matched:
                raise StateNetworkError(f"在 Release {tag} 找不到資產：{asset_name}")
            download_url = str(
                matched.get("url")
                or f"https://api.github.com/repos/{self.repo}/releases/assets/{matched['id']}"
            )
            headers = self._build_headers(accept="application/octet-stream", use_auth=True)
        else:
            encoded_tag = urllib.parse.quote(tag, safe="")
            encoded_name = urllib.parse.quote(asset_name, safe="")
            download_url = f"https://github.com/{self.repo}/releases/download/{encoded_tag}/{encoded_name}"
            headers = self._build_headers(accept="application/octet-stream", use_auth=False)

        _, body, _ = self._execute_request(
            download_url,
            method="GET",
            headers=headers,
            timeout=180.0,
        )
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        dst_path.write_bytes(body)
        return len(body)


# ---------------------------------------------------------------------------
# 分級驟降保護 (P1-1)
# ---------------------------------------------------------------------------


def check_shrink_guard(
    asset_key: AssetKey,
    *,
    prev_entry: dict[str, Any] | None,
    new_raw_bytes: int,
    new_sqlite_meta: dict[str, int] | None,
    allow_shrink: bool = False,
    warnings_out: list[str] | None = None,
) -> None:
    """分級驟降保護：players 零容忍、matches 減 1–3 筆告警放行（>3 或 >5% 阻斷）、體積驟降 >20% 阻斷。"""
    if allow_shrink or not isinstance(prev_entry, dict):
        return

    prev_raw_bytes = int(prev_entry.get("raw_bytes", 0) or 0)
    if prev_raw_bytes > 0 and new_raw_bytes < prev_raw_bytes:
        drop_ratio = (prev_raw_bytes - new_raw_bytes) / prev_raw_bytes
        if drop_ratio > 0.20:
            raise StateIntegrityError(
                f"[{asset_key}] 體積驟降 {drop_ratio * 100:.1f}% "
                f"（{prev_raw_bytes} → {new_raw_bytes} bytes，超過 20% 門檻）。若為預期縮減請加 --allow-shrink。"
            )

    if asset_key != "db" or not new_sqlite_meta:
        return
    prev_meta = prev_entry.get("sqlite_meta")
    if not isinstance(prev_meta, dict):
        return

    prev_players = int(prev_meta.get("players_count", 0) or 0)
    new_players = int(new_sqlite_meta.get("players_count", 0) or 0)
    if new_players < prev_players:
        raise StateIntegrityError(
            f"[db] players_count 減少 {prev_players - new_players} 筆"
            f"（{prev_players} → {new_players}，零容忍阻斷）。若為預期異動請加 --allow-shrink。"
        )

    prev_matches = int(prev_meta.get("matches_count", 0) or 0)
    new_matches = int(new_sqlite_meta.get("matches_count", 0) or 0)
    if new_matches < prev_matches:
        diff = prev_matches - new_matches
        match_ratio = (diff / prev_matches) if prev_matches > 0 else 1.0
        if diff > 3 or match_ratio > 0.05:
            raise StateIntegrityError(
                f"[db] matches_count 減少 {diff} 筆（{match_ratio * 100:.1f}%，"
                f"{prev_matches} → {new_matches}，超過 3 筆或 5% 門檻）。若為預期異動請加 --allow-shrink。"
            )
        _warn(
            f"[db] matches_count 減少 {diff} 筆（{prev_matches} → {new_matches}，相容雨延改期去重並放行）。",
            warnings_out,
        )


# ---------------------------------------------------------------------------
# 核心快照準備與公開操作 API
# ---------------------------------------------------------------------------


def _prepare_asset_payload(
    repo_root: Path,
    asset_key: AssetKey,
    tmp_dir: Path,
) -> dict[str, Any]:
    """驗證並壓縮單一資產至暫存空間，回傳中繼資料與壓縮位元組。"""
    spec = ASSET_SPECS[asset_key]
    local_rel = spec["local_path"]
    local_path = validate_relative_local_path(repo_root, local_rel)
    if not local_path.is_file():
        raise StateIntegrityError(f"找不到本機目標資產檔案：{local_path}")

    if spec["kind"] == "sqlite":
        snap_path = tmp_dir / f"{spec['prefix']}-snapshot.db"
        sqlite_meta = create_verified_sqlite_snapshot(local_path, snap_path)
        raw_bytes_data = snap_path.read_bytes()
        content_fp = compute_sqlite_content_fingerprint(snap_path)
    else:
        raw_bytes_data = normalize_json_lf_bytes(local_path.read_bytes())
        sqlite_meta = None
        content_fp = compute_json_content_fingerprint(raw_bytes_data)

    raw_sha256 = _sha256_bytes(raw_bytes_data)
    gz_bytes = gzip_compress_deterministic(raw_bytes_data, compresslevel=6)
    gz_sha256 = _sha256_bytes(gz_bytes)

    return {
        "asset_key": asset_key,
        "local_path": local_rel,
        "raw_sha256": raw_sha256,
        "raw_bytes": len(raw_bytes_data),
        "gzip_bytes_data": gz_bytes,
        "gzip_sha256": gz_sha256,
        "gzip_bytes": len(gz_bytes),
        "content_fingerprint": content_fp,
        "sqlite_meta": sqlite_meta,
    }


def _ensure_release(client: Any, tag: str, *, name: str, body: str) -> dict[str, Any]:
    release = client.get_release_by_tag(tag)
    if release is not None:
        return release
    return client.create_release(tag=tag, name=name, body=body)


def _max_revision_in_release(assets: Sequence[dict[str, Any]]) -> int:
    max_rev = 0
    for asset in assets:
        parsed = parse_asset_name(str(asset.get("name", "")))
        if parsed is not None:
            max_rev = max(max_rev, parsed[1])
    return max_rev


def _make_client(
    repo: str,
    token: str | None,
    client: Any | None = None,
    warnings_out: list[str] | None = None,
) -> Any:
    if client is not None:
        return client
    return GitHubReleaseClient(repo=repo, token=token, warnings_out=warnings_out)


def pull_state_assets(
    repo_root: Path,
    assets: Sequence[AssetKey] | str = ("db", "durations"),
    *,
    force: bool = False,
    verify_sqlite: bool = True,
    token: str | None = None,
    state_path: Path | None = None,
    repo: str | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """依 `data/pipeline_state.json` 拉取指定資產，快取命中時發送 0 次 HTTP 請求。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    keys = validate_asset_keys(assets)
    warnings: list[str] = []
    state = load_state_pointer(root, state_path=state_path, required=True)
    assert state is not None
    state_assets = state["assets"]
    default_tag = str(state.get("release_tag") or DEFAULT_RELEASE_TAG)
    resolved_repo = resolve_repo(repo, state)
    resolved_token = token if token is not None else resolve_token(None, root, require=False)

    gh_client: Any | None = client
    assets_changed: list[str] = []
    assets_skipped: list[str] = []
    total_transfer = 0

    for key in keys:
        entry = state_assets.get(key)
        if not isinstance(entry, dict):
            raise StatePointerMissingError(f"狀態指標檔缺少資產紀錄：{key}")
        rel_path = str(entry.get("local_path") or ASSET_SPECS[key]["local_path"])
        target_path = validate_relative_local_path(root, rel_path)
        expected_raw_sha = str(entry.get("raw_sha256", "")).lower()
        expected_gz_sha = str(entry.get("gzip_sha256", "")).lower()
        asset_name = str(entry.get("asset_name", ""))
        asset_tag = str(entry.get("release_tag") or default_tag)
        if not asset_name or not expected_raw_sha:
            raise StatePointerMissingError(f"狀態指標檔資產欄位不完整：{key}")

        # 命中快取則跳過下載（0 HTTP 請求）
        if not force and target_path.is_file():
            cache_hit = False
            if ASSET_SPECS[key]["kind"] == "json":
                try:
                    local_sha = _sha256_bytes(normalize_json_lf_bytes(target_path.read_bytes()))
                except StateIntegrityError:
                    local_sha = ""
                cache_hit = local_sha == expected_raw_sha
            else:
                local_sha = _sha256_file(target_path)
                if local_sha == expected_raw_sha:
                    cache_hit = True
                else:
                    # sqlite3.Connection.backup() 會改寫檔頭 7 bytes（change counter 等），
                    # 因此本機無待落盤 WAL 時補比對業務 content_fingerprint，避免剛 push 完誤重抓。
                    expected_fp = str(entry.get("content_fingerprint", "")).lower()
                    wal_path = Path(f"{target_path}-wal")
                    has_pending_wal = wal_path.exists() and wal_path.stat().st_size > 0
                    if expected_fp and not has_pending_wal:
                        try:
                            verify_sqlite_quick(target_path)
                            local_fp = compute_sqlite_content_fingerprint(target_path)
                            cache_hit = local_fp == expected_fp
                        except StateIntegrityError:
                            cache_hit = False
            if cache_hit:
                assets_skipped.append(key)
                continue

        if gh_client is None:
            gh_client = _make_client(resolved_repo, resolved_token, warnings_out=warnings)

        tmp_dir = Path(tempfile.mkdtemp(prefix=f"state_pull_{key}_"))
        try:
            gz_tmp = tmp_dir / asset_name
            transferred = int(gh_client.download_asset(asset_tag, asset_name, gz_tmp))
            total_transfer += transferred

            if expected_gz_sha:
                actual_gz_sha = _sha256_file(gz_tmp)
                if actual_gz_sha != expected_gz_sha:
                    raise StateIntegrityError(
                        f"[{key}] 下載壓縮檔 gzip_sha256 不符：expected={expected_gz_sha[:12]} actual={actual_gz_sha[:12]}"
                    )

            raw_tmp = tmp_dir / f"{ASSET_SPECS[key]['prefix']}-raw{ASSET_SPECS[key]['ext']}"
            _gzip_decompress_to_file(gz_tmp, raw_tmp)

            if ASSET_SPECS[key]["kind"] == "json":
                lf_bytes = normalize_json_lf_bytes(raw_tmp.read_bytes())
                raw_tmp.write_bytes(lf_bytes)
                actual_raw_sha = _sha256_bytes(lf_bytes)
            else:
                actual_raw_sha = _sha256_file(raw_tmp)

            if actual_raw_sha != expected_raw_sha:
                raise StateIntegrityError(
                    f"[{key}] 解壓後 raw_sha256 不符：expected={expected_raw_sha[:12]} actual={actual_raw_sha[:12]}"
                )

            if ASSET_SPECS[key]["kind"] == "sqlite" and verify_sqlite:
                verify_sqlite_quick(raw_tmp)

            if ASSET_SPECS[key]["kind"] == "sqlite":
                _remove_sqlite_sidecars(target_path)
            _atomic_replace_file(raw_tmp, target_path)
            assets_changed.append(key)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    duration_ms = int((time.monotonic() - t0) * 1000)
    return {
        "action": "pull",
        "status": "ok" if assets_changed else "skipped",
        "revision": int(state.get("revision", 0) or 0),
        "assets_changed": assets_changed,
        "assets_skipped": assets_skipped,
        "total_transfer_bytes": total_transfer,
        "duration_ms": duration_ms,
        "monthly_backup_created": False,
        "pruned_count": 0,
        "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
        "warnings": warnings,
    }


def prune_release_assets(
    repo_root: Path,
    *,
    keep_versions: int = KEEP_VERSIONS_PER_ASSET,
    grace_seconds: int = PRUNE_GRACE_SECONDS,
    tag: str = DEFAULT_RELEASE_TAG,
    token: str | None = None,
    repo: str | None = None,
    client: Any | None = None,
    now_utc: dt.datetime | None = None,
    state_data: dict[str, Any] | None = None,
    release: dict[str, Any] | None = None,
    release_assets: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """清理超額舊資產（永遠保護指標指向版＋近 `keep_versions` 版＋上傳未滿寬限期之資產）。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    warnings: list[str] = []
    state = state_data if state_data is not None else load_state_pointer(root, required=False)
    resolved_repo = resolve_repo(repo, state)
    resolved_token = token if token is not None else resolve_token(None, root, require=(client is None))
    gh_client = _make_client(resolved_repo, resolved_token, client=client, warnings_out=warnings)

    rel = release if release is not None else gh_client.get_release_by_tag(tag)
    if rel is None:
        return {
            "action": "prune",
            "status": "skipped",
            "revision": int(state.get("revision", 0) or 0) if state else 0,
            "assets_changed": [],
            "total_transfer_bytes": 0,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "monthly_backup_created": False,
            "pruned_count": 0,
            "pruned_assets": [],
            "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
            "warnings": warnings,
        }

    assets_list = list(release_assets) if release_assets is not None else gh_client.list_release_assets(int(rel["id"]))
    protected_names: set[str] = set()
    if isinstance(state, dict) and isinstance(state.get("assets"), dict):
        for entry in state["assets"].values():
            if isinstance(entry, dict) and entry.get("asset_name"):
                protected_names.add(str(entry["asset_name"]))

    grouped: dict[AssetKey, list[tuple[int, str, dict[str, Any]]]] = {k: [] for k in ASSET_SPECS}
    for asset in assets_list:
        name = str(asset.get("name", ""))
        parsed = parse_asset_name(name)
        if parsed is None:
            continue
        asset_key, rev, _sha8 = parsed
        ts_str = str(asset.get("created_at") or asset.get("updated_at") or "")
        grouped[asset_key].append((rev, ts_str, asset))

    for items in grouped.values():
        items.sort(key=lambda tup: (tup[0], tup[1], str(tup[2].get("name", ""))), reverse=True)
        for _rev, _ts, asset in items[: max(0, keep_versions)]:
            protected_names.add(str(asset.get("name", "")))

    now = _now_utc(now_utc)
    pruned_assets: list[str] = []
    for items in grouped.values():
        for _rev, ts_str, asset in items:
            name = str(asset.get("name", ""))
            if name in protected_names:
                continue
            created_at = _parse_iso_utc(ts_str)
            if created_at is not None and (now - created_at).total_seconds() < grace_seconds:
                continue
            asset_id = asset.get("id")
            if asset_id:
                gh_client.delete_asset(int(asset_id))
                pruned_assets.append(name)

    return {
        "action": "prune",
        "status": "ok",
        "revision": int(state.get("revision", 0) or 0) if state else 0,
        "assets_changed": [],
        "total_transfer_bytes": 0,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "monthly_backup_created": False,
        "pruned_count": len(pruned_assets),
        "pruned_assets": pruned_assets,
        "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
        "warnings": warnings,
    }


def backup_monthly_release(
    repo_root: Path,
    *,
    tag: str | None = None,
    token: str | None = None,
    repo: str | None = None,
    client: Any | None = None,
    now_utc: dt.datetime | None = None,
    prepared_map: dict[AssetKey, dict[str, Any]] | None = None,
    revision: int | None = None,
) -> dict[str, Any]:
    """建立不可變月度冷備份 Release（預設 `data-backup-YYYY-MM`，已存在則跳過）。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    warnings: list[str] = []
    now = _now_utc(now_utc)
    backup_tag = tag or f"data-backup-{now.astimezone(TAIPEI_TZ).strftime('%Y-%m')}"
    state = load_state_pointer(root, required=False)
    resolved_repo = resolve_repo(repo, state)
    resolved_token = token if token is not None else resolve_token(None, root, require=(client is None))
    gh_client = _make_client(resolved_repo, resolved_token, client=client, warnings_out=warnings)

    existing_rel = gh_client.get_release_by_tag(backup_tag)
    if existing_rel is not None:
        return {
            "action": "backup-monthly",
            "status": "skipped",
            "revision": int(revision if revision is not None else (state.get("revision", 0) if state else 0)),
            "backup_tag": backup_tag,
            "assets_changed": [],
            "total_transfer_bytes": 0,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "monthly_backup_created": False,
            "pruned_count": 0,
            "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
            "warnings": warnings,
        }

    eff_rev = int(revision if revision is not None else (state.get("revision", 1) if state else 1))
    tmp_dir = Path(tempfile.mkdtemp(prefix="state_backup_"))
    uploaded_names: list[str] = []
    total_transfer = 0
    try:
        payloads: dict[AssetKey, dict[str, Any]] = dict(prepared_map or {})
        target_keys: list[AssetKey] = []
        if state and isinstance(state.get("assets"), dict):
            for k in ASSET_SPECS:
                if k in state["assets"] or k in payloads:
                    target_keys.append(k)
        else:
            target_keys = list(ASSET_SPECS.keys())

        for k in target_keys:
            if k not in payloads:
                local_path = validate_relative_local_path(root, ASSET_SPECS[k]["local_path"])
                if local_path.is_file():
                    payloads[k] = _prepare_asset_payload(root, k, tmp_dir)

        if not payloads:
            raise StateIntegrityError("月度備份失敗：沒有可用的本機資產。")

        rel = gh_client.create_release(
            tag=backup_tag,
            name=f"State Snapshot Backup ({backup_tag})",
            body=f"ADR-01 不可變月度冷備份快照（revision r{eff_rev:06d}，建立於 {_format_taipei_iso(now)}）。",
        )
        for k, info in payloads.items():
            # 若指標已記錄資產名稱且屬於同版本，優先沿用該檔名以利對應
            state_entry = (
                state.get("assets", {}).get(k) if isinstance(state, dict) else None
            )
            if (
                isinstance(state_entry, dict)
                and state_entry.get("asset_name")
                and str(state_entry.get("raw_sha256", "")).lower() == info["raw_sha256"]
            ):
                asset_name = str(state_entry["asset_name"])
            else:
                asset_name = build_asset_name(k, eff_rev, info["raw_sha256"])
            gh_client.upload_asset(int(rel["id"]), asset_name, info["gzip_bytes_data"])
            total_transfer += int(info["gzip_bytes"])
            uploaded_names.append(asset_name)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return {
        "action": "backup-monthly",
        "status": "ok",
        "revision": eff_rev,
        "backup_tag": backup_tag,
        "assets_changed": uploaded_names,
        "total_transfer_bytes": total_transfer,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "monthly_backup_created": True,
        "pruned_count": 0,
        "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
        "warnings": warnings,
    }


def push_state_assets(
    repo_root: Path,
    assets: Sequence[AssetKey] | str = ("db", "durations"),
    *,
    source: str = "manual",
    token: str | None = None,
    force: bool = False,
    allow_shrink: bool = False,
    keep_versions: int = KEEP_VERSIONS_PER_ASSET,
    enable_monthly_backup: bool = True,
    dry_run: bool = False,
    repo: str | None = None,
    state_path: Path | None = None,
    client: Any | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """Copy-on-Write 推送本機異動資產至 Rolling Release `data-latest`。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    ptr_path = Path(state_path) if state_path is not None else root / STATE_POINTER_PATH
    keys = validate_asset_keys(assets)
    warnings: list[str] = []
    now = _now_utc(now_utc)
    now_iso = _format_taipei_iso(now)

    prev_state = load_state_pointer(root, state_path=ptr_path, required=False)
    prev_assets: dict[str, Any] = dict(prev_state.get("assets", {})) if prev_state else {}
    local_pointer_rev = int(prev_state.get("revision", 0) or 0) if prev_state else 0
    resolved_repo = resolve_repo(repo, prev_state)

    tmp_dir = Path(tempfile.mkdtemp(prefix="state_push_"))
    try:
        prepared: dict[AssetKey, dict[str, Any]] = {}
        changed_keys: list[AssetKey] = []

        for key in keys:
            info = _prepare_asset_payload(root, key, tmp_dir)
            prev_entry = prev_assets.get(key) if isinstance(prev_assets.get(key), dict) else None
            check_shrink_guard(
                key,
                prev_entry=prev_entry,
                new_raw_bytes=info["raw_bytes"],
                new_sqlite_meta=info["sqlite_meta"],
                allow_shrink=allow_shrink,
                warnings_out=warnings,
            )
            prepared[key] = info
            prev_fp = str(prev_entry.get("content_fingerprint", "")) if prev_entry else ""
            if force or prev_entry is None or info["content_fingerprint"] != prev_fp:
                changed_keys.append(key)

        if not changed_keys:
            return {
                "action": "push",
                "status": "skipped",
                "revision": local_pointer_rev,
                "assets_changed": [],
                "total_transfer_bytes": 0,
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "monthly_backup_created": False,
                "pruned_count": 0,
                "rate_limit_remaining": getattr(client, "rate_limit_remaining", None) if client else None,
                "warnings": warnings,
            }

        resolved_token = token if token is not None else resolve_token(None, root, require=(not dry_run and client is None))
        gh_client = _make_client(resolved_repo, resolved_token, client=client, warnings_out=warnings)

        # P0-2: 樂觀併發檢核僅對照遠端 main 分支指標（404 視為 0）
        remote_main_rev = int(gh_client.get_remote_main_state_revision())
        if not force and remote_main_rev > local_pointer_rev:
            raise StateConflictError(
                f"樂觀併發衝突：遠端 main 指標 revision={remote_main_rev} > 本機指標 revision={local_pointer_rev}；"
                "請先執行 `git pull` 與 `scripts/state_store.py pull` 後重試。"
            )

        existing_release = gh_client.get_release_by_tag(DEFAULT_RELEASE_TAG)
        release_assets: list[dict[str, Any]] = []
        if existing_release is not None:
            release_assets = gh_client.list_release_assets(int(existing_release["id"]))
        remote_release_max_rev = _max_revision_in_release(release_assets)
        next_rev = max(local_pointer_rev, remote_main_rev, remote_release_max_rev) + 1

        if dry_run:
            return {
                "action": "push",
                "status": "dry_run",
                "revision": next_rev,
                "assets_changed": list(changed_keys),
                "total_transfer_bytes": sum(prepared[k]["gzip_bytes"] for k in changed_keys),
                "duration_ms": int((time.monotonic() - t0) * 1000),
                "monthly_backup_created": False,
                "pruned_count": 0,
                "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
                "warnings": warnings,
            }

        release = existing_release
        if release is None:
            release = gh_client.create_release(
                tag=DEFAULT_RELEASE_TAG,
                name="Data Pipeline Latest State (Rolling)",
                body="ADR-01 滾動式狀態快照倉庫（Copy-on-Write 版本化資產，由 scripts/state_store.py 自動維護）。",
            )
            release_assets = []
        release_id = int(release["id"])

        new_assets_section: dict[str, Any] = dict(prev_assets)
        total_transfer = 0
        uploaded_names: list[str] = []

        for key in changed_keys:
            info = prepared[key]
            asset_name = build_asset_name(key, next_rev, info["raw_sha256"])
            uploaded = gh_client.upload_asset(release_id, asset_name, info["gzip_bytes_data"])
            total_transfer += int(info["gzip_bytes"])
            uploaded_names.append(asset_name)
            release_assets.append(uploaded)

            entry: dict[str, Any] = {
                "local_path": info["local_path"],
                "asset_name": asset_name,
                "codec": "gzip",
                "raw_sha256": info["raw_sha256"],
                "raw_bytes": info["raw_bytes"],
                "gzip_sha256": info["gzip_sha256"],
                "gzip_bytes": info["gzip_bytes"],
                "content_fingerprint": info["content_fingerprint"],
                "updated_at": now_iso,
            }
            if info["sqlite_meta"] is not None:
                entry["sqlite_meta"] = info["sqlite_meta"]
            new_assets_section[key] = entry

        last_monthly_tag = str(prev_state.get("last_monthly_backup_tag", "")) if prev_state else ""
        monthly_created = False
        new_pointer: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "repository": resolved_repo,
            "release_tag": DEFAULT_RELEASE_TAG,
            "revision": next_rev,
            "updated_at": now_iso,
            "updated_by": source,
            "assets": new_assets_section,
            "last_monthly_backup_tag": last_monthly_tag or None,
        }

        if enable_monthly_backup:
            month_tag = f"data-backup-{now.astimezone(TAIPEI_TZ).strftime('%Y-%m')}"
            if month_tag != last_monthly_tag or gh_client.get_release_by_tag(month_tag) is None:
                backup_map: dict[AssetKey, dict[str, Any]] = dict(prepared)
                for k in new_assets_section:
                    if k in ASSET_SPECS and k not in backup_map:
                        other_key: AssetKey = k  # type: ignore[assignment]
                        lp = validate_relative_local_path(root, ASSET_SPECS[other_key]["local_path"])
                        if lp.is_file():
                            backup_map[other_key] = _prepare_asset_payload(root, other_key, tmp_dir)

                backup_rel = gh_client.get_release_by_tag(month_tag)
                if backup_rel is None:
                    backup_rel = gh_client.create_release(
                        tag=month_tag,
                        name=f"State Snapshot Backup ({month_tag})",
                        body=(
                            f"ADR-01 不可變月度冷備份快照（revision r{next_rev:06d}，"
                            f"建立於 {now_iso}，來源 {source}）。"
                        ),
                    )
                    for k, info in backup_map.items():
                        b_name = str(new_assets_section.get(k, {}).get("asset_name") or build_asset_name(k, next_rev, info["raw_sha256"]))
                        gh_client.upload_asset(int(backup_rel["id"]), b_name, info["gzip_bytes_data"])
                        total_transfer += int(info["gzip_bytes"])
                    monthly_created = True
                new_pointer["last_monthly_backup_tag"] = month_tag

        _write_json_atomic_lf(ptr_path, new_pointer)

        prune_res = prune_release_assets(
            root,
            keep_versions=keep_versions,
            grace_seconds=PRUNE_GRACE_SECONDS,
            tag=DEFAULT_RELEASE_TAG,
            token=resolved_token,
            repo=resolved_repo,
            client=gh_client,
            now_utc=now,
            state_data=new_pointer,
            release=release,
            release_assets=release_assets,
        )

        return {
            "action": "push",
            "status": "ok",
            "revision": next_rev,
            "assets_changed": list(changed_keys),
            "uploaded_assets": uploaded_names,
            "total_transfer_bytes": total_transfer,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "monthly_backup_created": monthly_created,
            "last_monthly_backup_tag": new_pointer.get("last_monthly_backup_tag"),
            "pruned_count": int(prune_res.get("pruned_count", 0)),
            "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
            "warnings": warnings,
        }
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def verify_state_assets(
    repo_root: Path,
    assets: Sequence[AssetKey] | str = ("db", "durations"),
    *,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """驗證本機檔案與 `data/pipeline_state.json` SHA-256 及 SQLite 完整性。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    keys = validate_asset_keys(assets)
    state = load_state_pointer(root, state_path=state_path, required=True)
    assert state is not None
    state_assets = state["assets"]

    checked: list[str] = []
    for key in keys:
        entry = state_assets.get(key)
        if not isinstance(entry, dict):
            raise StatePointerMissingError(f"狀態指標檔缺少資產紀錄：{key}")
        rel_path = str(entry.get("local_path") or ASSET_SPECS[key]["local_path"])
        target_path = validate_relative_local_path(root, rel_path)
        if not target_path.is_file():
            raise StateIntegrityError(f"[{key}] 本機檔案不存在：{target_path}")
        expected_sha = str(entry.get("raw_sha256", "")).lower()
        if ASSET_SPECS[key]["kind"] == "json":
            actual_sha = _sha256_bytes(normalize_json_lf_bytes(target_path.read_bytes()))
        else:
            actual_sha = _sha256_file(target_path)
        if actual_sha != expected_sha:
            # sqlite3.Connection.backup() 會改寫檔頭 7 bytes；若為 SQLite 且無待落盤 WAL，
            # 改以快照的完整性檢查＋業務 content_fingerprint 確認是否 100% 邏輯一致。
            matched_by_fp = False
            if ASSET_SPECS[key]["kind"] == "sqlite":
                expected_fp = str(entry.get("content_fingerprint", "")).lower()
                wal_path = Path(f"{target_path}-wal")
                has_pending_wal = wal_path.exists() and wal_path.stat().st_size > 0
                if expected_fp and not has_pending_wal:
                    tmp_dir = Path(tempfile.mkdtemp(prefix="state_verify_"))
                    try:
                        snap_tmp = tmp_dir / "verify.db"
                        create_verified_sqlite_snapshot(target_path, snap_tmp)
                        local_fp = compute_sqlite_content_fingerprint(snap_tmp)
                        if local_fp == expected_fp:
                            matched_by_fp = True
                    finally:
                        shutil.rmtree(tmp_dir, ignore_errors=True)
            if not matched_by_fp:
                raise StateIntegrityError(
                    f"[{key}] 本機 raw_sha256 與指標檔不符：expected={expected_sha[:12]} actual={actual_sha[:12]}"
                )
        elif ASSET_SPECS[key]["kind"] == "sqlite":
            tmp_dir = Path(tempfile.mkdtemp(prefix="state_verify_"))
            try:
                create_verified_sqlite_snapshot(target_path, tmp_dir / "verify.db")
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        checked.append(key)

    return {
        "action": "verify",
        "status": "ok",
        "revision": int(state.get("revision", 0) or 0),
        "assets_changed": [],
        "assets_verified": checked,
        "total_transfer_bytes": 0,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "monthly_backup_created": False,
        "pruned_count": 0,
        "rate_limit_remaining": None,
        "warnings": [],
    }


def rollback_state_asset(
    repo_root: Path,
    asset: AssetKey | str,
    *,
    target_asset_name: str | None = None,
    from_tag: str = DEFAULT_RELEASE_TAG,
    token: str | None = None,
    repo: str | None = None,
    state_path: Path | None = None,
    client: Any | None = None,
    now_utc: dt.datetime | None = None,
) -> dict[str, Any]:
    """將本機與指標檔回滾至指定歷史資產（預設取前一版），並完成完整性驗證。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    ptr_path = Path(state_path) if state_path is not None else root / STATE_POINTER_PATH
    key = validate_asset_keys([asset])[0]
    spec = ASSET_SPECS[key]
    warnings: list[str] = []

    state = load_state_pointer(root, state_path=ptr_path, required=True)
    assert state is not None
    state_assets = dict(state["assets"])
    cur_entry = state_assets.get(key)
    cur_asset_name = str(cur_entry.get("asset_name", "")) if isinstance(cur_entry, dict) else ""

    resolved_repo = resolve_repo(repo, state)
    resolved_token = token if token is not None else resolve_token(None, root, require=False)
    gh_client = _make_client(resolved_repo, resolved_token, client=client, warnings_out=warnings)

    release = gh_client.get_release_by_tag(from_tag)
    if release is None:
        raise StateNetworkError(f"找不到回滾來源 Release：{from_tag}")
    assets_list = gh_client.list_release_assets(int(release["id"]))

    candidates: list[tuple[int, str, dict[str, Any]]] = []
    for item in assets_list:
        name = str(item.get("name", ""))
        parsed = parse_asset_name(name)
        if parsed is None or parsed[0] != key:
            continue
        candidates.append((parsed[1], str(item.get("created_at") or ""), item))
    candidates.sort(key=lambda tup: (tup[0], tup[1], str(tup[2].get("name", ""))), reverse=True)

    chosen_name = target_asset_name
    if not chosen_name:
        for _rev, _ts, item in candidates:
            name = str(item.get("name", ""))
            if from_tag == DEFAULT_RELEASE_TAG and name == cur_asset_name:
                continue
            chosen_name = name
            break
    if not chosen_name:
        raise StateStoreError(f"在 Release {from_tag} 找不到可供回滾的 {key} 歷史資產。")

    tmp_dir = Path(tempfile.mkdtemp(prefix=f"state_rollback_{key}_"))
    total_transfer = 0
    try:
        gz_tmp = tmp_dir / chosen_name
        total_transfer = int(gh_client.download_asset(from_tag, chosen_name, gz_tmp))
        gz_bytes = gz_tmp.read_bytes()
        gz_sha256 = _sha256_bytes(gz_bytes)

        raw_tmp = tmp_dir / f"{spec['prefix']}-rollback{spec['ext']}"
        _gzip_decompress_to_file(gz_tmp, raw_tmp)

        sqlite_meta: dict[str, int] | None = None
        if spec["kind"] == "sqlite":
            snap_tmp = tmp_dir / f"{spec['prefix']}-verified.db"
            sqlite_meta = create_verified_sqlite_snapshot(raw_tmp, snap_tmp)
            raw_sha256 = _sha256_file(snap_tmp)
            raw_size = snap_tmp.stat().st_size
            content_fp = compute_sqlite_content_fingerprint(snap_tmp)
            final_tmp = snap_tmp
        else:
            lf_bytes = normalize_json_lf_bytes(raw_tmp.read_bytes())
            raw_tmp.write_bytes(lf_bytes)
            raw_sha256 = _sha256_bytes(lf_bytes)
            raw_size = len(lf_bytes)
            content_fp = compute_json_content_fingerprint(lf_bytes)
            final_tmp = raw_tmp

        target_path = validate_relative_local_path(root, spec["local_path"])
        if spec["kind"] == "sqlite":
            _remove_sqlite_sidecars(target_path)
        _atomic_replace_file(final_tmp, target_path)

        now_iso = _format_taipei_iso(now_utc)
        next_rev = int(state.get("revision", 0) or 0) + 1
        new_entry: dict[str, Any] = {
            "local_path": spec["local_path"],
            "asset_name": chosen_name,
            "codec": "gzip",
            "raw_sha256": raw_sha256,
            "raw_bytes": raw_size,
            "gzip_sha256": gz_sha256,
            "gzip_bytes": len(gz_bytes),
            "content_fingerprint": content_fp,
            "updated_at": now_iso,
        }
        if sqlite_meta is not None:
            new_entry["sqlite_meta"] = sqlite_meta
        if from_tag != DEFAULT_RELEASE_TAG:
            new_entry["release_tag"] = from_tag

        state_assets[key] = new_entry
        new_pointer = dict(state)
        new_pointer["revision"] = next_rev
        new_pointer["updated_at"] = now_iso
        new_pointer["updated_by"] = f"rollback:{from_tag}"
        new_pointer["assets"] = state_assets
        _write_json_atomic_lf(ptr_path, new_pointer)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    return {
        "action": "rollback",
        "status": "ok",
        "revision": next_rev,
        "assets_changed": [key],
        "rolled_back_to": chosen_name,
        "from_tag": from_tag,
        "total_transfer_bytes": total_transfer,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "monthly_backup_created": False,
        "pruned_count": 0,
        "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
        "warnings": warnings,
    }


def get_state_status(
    repo_root: Path,
    *,
    tag: str = DEFAULT_RELEASE_TAG,
    token: str | None = None,
    repo: str | None = None,
    state_path: Path | None = None,
    client: Any | None = None,
) -> dict[str, Any]:
    """檢視本機指標狀態與遠端 Release 保留版本清單。"""
    t0 = time.monotonic()
    root = Path(repo_root)
    warnings: list[str] = []
    state = load_state_pointer(root, state_path=state_path, required=False)
    resolved_repo = resolve_repo(repo, state)
    resolved_token = token if token is not None else resolve_token(None, root, require=False)
    gh_client = _make_client(resolved_repo, resolved_token, client=client, warnings_out=warnings)

    release = gh_client.get_release_by_tag(tag)
    remote_assets: list[dict[str, Any]] = []
    if release is not None:
        raw_assets = gh_client.list_release_assets(int(release["id"]))
        for item in raw_assets:
            remote_assets.append(
                {
                    "name": item.get("name"),
                    "size": item.get("size"),
                    "state": item.get("state"),
                    "created_at": item.get("created_at"),
                }
            )
        remote_assets.sort(key=lambda a: str(a.get("name", "")), reverse=True)

    return {
        "action": "status",
        "status": "ok",
        "repository": resolved_repo,
        "release_tag": tag,
        "revision": int(state.get("revision", 0) or 0) if state else None,
        "pointer_exists": state is not None,
        "last_monthly_backup_tag": state.get("last_monthly_backup_tag") if state else None,
        "pointer_assets": {
            k: {
                "asset_name": v.get("asset_name"),
                "raw_bytes": v.get("raw_bytes"),
                "gzip_bytes": v.get("gzip_bytes"),
            }
            for k, v in (state.get("assets", {}) if state else {}).items()
            if isinstance(v, dict)
        },
        "remote_release_exists": release is not None,
        "remote_assets": remote_assets,
        "assets_changed": [],
        "total_transfer_bytes": 0,
        "duration_ms": int((time.monotonic() - t0) * 1000),
        "monthly_backup_created": False,
        "pruned_count": 0,
        "rate_limit_remaining": getattr(gh_client, "rate_limit_remaining", None),
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# CLI 入口與 GITHUB_STEP_SUMMARY 輸出
# ---------------------------------------------------------------------------


def _write_step_summary(summary: dict[str, Any]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not summary_path:
        return
    lines = [
        "### ADR-01 狀態快照同步摘要",
        "",
        "| 項目 | 數值 |",
        "| :--- | :--- |",
        f"| 動作 (`action`) | `{summary.get('action')}` |",
        f"| 狀態 (`status`) | `{summary.get('status')}` |",
        f"| 版本 (`revision`) | `{summary.get('revision')}` |",
        f"| 異動資產 | `{', '.join(summary.get('assets_changed') or []) or '無'}` |",
        f"| 傳輸體積 | `{summary.get('total_transfer_bytes', 0)} bytes` |",
        f"| 月度備份新建 | `{summary.get('monthly_backup_created', False)}` |",
        f"| 清理舊資產數 | `{summary.get('pruned_count', 0)}` |",
        f"| 耗時 | `{summary.get('duration_ms', 0)} ms` |",
        f"| API 剩餘配額 | `{summary.get('rate_limit_remaining')}` |",
        "",
    ]
    try:
        with open(summary_path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    except OSError:
        pass


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="台中小海盜數據庫 — GitHub Releases 狀態快照同步工具 (ADR-01)"
    )
    parser.add_argument("--repo-root", type=str, default=".", help="專案根目錄")
    parser.add_argument("--repo", type=str, default=None, help="GitHub repository (owner/name)")
    parser.add_argument("--token", type=str, default=None, help="GitHub Token（省略時自動解析）")
    parser.add_argument("--json-summary", action="store_true", help="同步寫入 GITHUB_STEP_SUMMARY 摘要表")

    common_sub = argparse.ArgumentParser(add_help=False)
    common_sub.add_argument(
        "--json-summary",
        action="store_true",
        default=argparse.SUPPRESS,
        help="同步寫入 GITHUB_STEP_SUMMARY 摘要表",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_pull = sub.add_parser("pull", parents=[common_sub], help="依 data/pipeline_state.json 拉取快照資產")
    p_pull.add_argument("--assets", type=str, default="db,durations")
    p_pull.add_argument("--force", action="store_true")
    p_pull.add_argument("--no-verify-sqlite", action="store_true")

    p_push = sub.add_parser("push", parents=[common_sub], help="Copy-on-Write 推送異動資產至 data-latest Release")
    p_push.add_argument("--assets", type=str, default="db,durations")
    p_push.add_argument("--source", type=str, default="manual")
    p_push.add_argument("--force", action="store_true")
    p_push.add_argument("--allow-shrink", action="store_true")
    p_push.add_argument("--keep", type=int, default=KEEP_VERSIONS_PER_ASSET)
    p_push.add_argument("--no-monthly-backup", action="store_true")
    p_push.add_argument("--dry-run", action="store_true")

    p_verify = sub.add_parser("verify", parents=[common_sub], help="檢查本機資產與 data/pipeline_state.json 一致性")
    p_verify.add_argument("--assets", type=str, default="db,durations")

    p_status = sub.add_parser("status", parents=[common_sub], help="檢視本機指標狀態與遠端保留版本清單")
    p_status.add_argument("--tag", type=str, default=DEFAULT_RELEASE_TAG)

    p_backup = sub.add_parser("backup-monthly", parents=[common_sub], help="手動建立不可變月度備份 Release")
    p_backup.add_argument("--tag", type=str, default=None)

    p_prune = sub.add_parser("prune", parents=[common_sub], help="清理超額過期舊資產")
    p_prune.add_argument("--tag", type=str, default=DEFAULT_RELEASE_TAG)
    p_prune.add_argument("--keep", type=int, default=KEEP_VERSIONS_PER_ASSET)
    p_prune.add_argument("--grace-seconds", type=int, default=PRUNE_GRACE_SECONDS)

    p_rollback = sub.add_parser("rollback", parents=[common_sub], help="緊急回滾至前一版或指定封存點")
    p_rollback.add_argument("--asset", type=str, required=True, choices=tuple(ASSET_SPECS.keys()))
    p_rollback.add_argument("--target-asset-name", type=str, default=None)
    p_rollback.add_argument("--from-tag", type=str, default=DEFAULT_RELEASE_TAG)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    root = Path(args.repo_root)
    cmd = args.command
    t0 = time.monotonic()

    try:
        if cmd == "pull":
            summary = pull_state_assets(
                root,
                assets=args.assets,
                force=args.force,
                verify_sqlite=not args.no_verify_sqlite,
                token=args.token,
                repo=args.repo,
            )
        elif cmd == "push":
            summary = push_state_assets(
                root,
                assets=args.assets,
                source=args.source,
                token=args.token,
                force=args.force,
                allow_shrink=args.allow_shrink,
                keep_versions=args.keep,
                enable_monthly_backup=not args.no_monthly_backup,
                dry_run=args.dry_run,
                repo=args.repo,
            )
        elif cmd == "verify":
            summary = verify_state_assets(root, assets=args.assets)
        elif cmd == "status":
            summary = get_state_status(root, tag=args.tag, token=args.token, repo=args.repo)
        elif cmd == "backup-monthly":
            summary = backup_monthly_release(root, tag=args.tag, token=args.token, repo=args.repo)
        elif cmd == "prune":
            summary = prune_release_assets(
                root,
                keep_versions=args.keep,
                grace_seconds=args.grace_seconds,
                tag=args.tag,
                token=args.token,
                repo=args.repo,
            )
        elif cmd == "rollback":
            summary = rollback_state_asset(
                root,
                asset=args.asset,
                target_asset_name=args.target_asset_name,
                from_tag=args.from_tag,
                token=args.token,
                repo=args.repo,
            )
        else:
            raise StateConfigError(f"未知子命令：{cmd}")

        print(json.dumps(summary, ensure_ascii=False), flush=True)
        if args.json_summary:
            _write_step_summary(summary)
        return 0
    except StateStoreError as exc:
        err_msg = _redact_token(str(exc), args.token)
        err_summary = {
            "action": cmd,
            "status": "failed",
            "revision": None,
            "assets_changed": [],
            "total_transfer_bytes": 0,
            "duration_ms": int((time.monotonic() - t0) * 1000),
            "monthly_backup_created": False,
            "pruned_count": 0,
            "rate_limit_remaining": None,
            "error": err_msg,
        }
        print(json.dumps(err_summary, ensure_ascii=False), file=sys.stderr, flush=True)
        if args.json_summary:
            _write_step_summary(err_summary)
        return exc.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
