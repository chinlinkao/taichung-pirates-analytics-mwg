"""偵測新完賽且具官方逐打席文字紀錄之比賽，自動入列 Google Sheet 優先佇列 (src/batch_queue_enqueue.py)。

職責：
- 讀取線上 Google Sheet `CONFIG` 分頁與雙佇列分頁（`new_games_queue` / `baseball_pa_batch_queue`）。
- 嚴格執行 6 項入列條件篩選（含禮貌呼叫 `match_events.py` 驗證逐打席事件 > 0、海盜內戰雙視角歸併、跨雙分頁聯集去重與歷史切齊保護 `--since`）。
- 依目標分頁前綴（優先分頁 `N001+`、舊分頁 `G171+`）組裝 A–P 16 欄並僅透過 `values.append` 安全追加至尾端。
- 遵守 `CONFIG` 協調契約：絕不覆蓋人工 `PAUSED` 或熔斷 `AUTO_PAUSED`；僅在 `--reactivate-completed` 且 `STATUS == COMPLETED` 與 `PRIORITY_BUCKET_SIZE == 0` 時喚醒為 `ACTIVE`。
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Optional

# 支援直接執行腳本時能匯入專案根目錄模組
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.clips_manifest import DEFAULT_MANIFEST_CACHE_DIR, extract_youtube_video_id
from src.db import DEFAULT_DB_PATH, get_db_connection
from src.highlights_sync import SHEETS_SCOPES, build_google_credentials
from src.match_events import extract_site_match_id, fetch_and_parse_matches

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    load_dotenv = None

try:
    from googleapiclient.discovery import build
except ImportError:  # pragma: no cover
    build = None

DEFAULT_PRIORITY_QUEUE_SHEET = "new_games_queue"
DEFAULT_LEGACY_QUEUE_SHEET = "baseball_pa_batch_queue"
DEFAULT_CONFIG_SHEET = "CONFIG"
DEFAULT_SINCE_DATE = "2026-12-01"

QUEUE_HEADERS_16: tuple[str, ...] = (
    "job_id",
    "game_date",
    "game_name",
    "youtube_url",
    "yt_video_id",
    "official_pbp_url",
    "official_game_id",
    "pure_visual",
    "status",
    "attempts",
    "pa_count",
    "needs_review_count",
    "drive_folder_url",
    "error_note",
    "updated_at",
    "youtube_url_2",
)

ILLEGAL_DRIVE_CHARS_RE = re.compile(r'[\\/:*?"<>|]+')
_YOUTUBE_ID_IN_URL_RE = re.compile(
    r"(?:[?&]v=|youtu\.be/|/live/|/shorts/|/embed/)([A-Za-z0-9_-]{11})"
)
_CONFIG_HEADER_KEYS = {"key", "parameter", "param", "name", "參數", "參數鍵名", "鍵名"}


def _load_env_if_available() -> None:
    if load_dotenv is not None:
        load_dotenv(override=False)


def sanitize_game_name(raw_name: str) -> str:
    """移除 Google Drive 資料夾與檔案系統非法字元，並將空白轉為底線。"""
    cleaned = ILLEGAL_DRIVE_CHARS_RE.sub("_", (raw_name or "").strip())
    cleaned = re.sub(r"\s+", "_", cleaned)
    cleaned = re.sub(r"_+", "_", cleaned).strip("_")
    if not cleaned:
        raise ValueError("清理非法字元後 game_name 為空")
    return cleaned


def normalize_game_date(raw_date: str) -> str:
    """將 YYYY-MM-DD、YYYY/M/D、YYYY.M.D 或 YYYYMMDD 正規化為 8 碼 YYYYMMDD。"""
    raw = (raw_date or "").strip()
    if not raw:
        raise ValueError("game_date 為空")

    digits_only = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", raw)
    if digits_only:
        y, m, d = (
            int(digits_only.group(1)),
            int(digits_only.group(2)),
            int(digits_only.group(3)),
        )
    else:
        sep_match = re.fullmatch(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", raw)
        if not sep_match:
            raise ValueError(
                f"無法識別的 game_date 格式（需 YYYYMMDD / YYYY-MM-DD / YYYY/M/D）: {raw}"
            )
        y, m, d = (
            int(sep_match.group(1)),
            int(sep_match.group(2)),
            int(sep_match.group(3)),
        )

    validated = dt.date(y, m, d)
    return validated.strftime("%Y%m%d")


def extract_official_game_id(pbp_url: Optional[str]) -> str:
    """從 myscore.games 官方文字紀錄網址萃取單場 id（複用 extract_site_match_id）。"""
    return (extract_site_match_id(pbp_url) or "").strip()


def extract_all_youtube_ids(raw_value: Optional[str]) -> set[str]:
    """從儲存格字串萃取所有 11 碼 YouTube video_id（支援逗號／空白／分號分隔）。"""
    ids: set[str] = set()
    text = (raw_value or "").strip()
    if not text:
        return ids
    for token in re.split(r"[\s,;]+", text):
        vid = extract_youtube_video_id(token)
        if vid:
            ids.add(vid)
    for m in _YOUTUBE_ID_IN_URL_RE.finditer(text):
        ids.add(m.group(1))
    return ids


def resolve_job_id_prefix(
    sheet_name: str, legacy_sheet: str = DEFAULT_LEGACY_QUEUE_SHEET
) -> str:
    """依目標工作表名稱決定 job_id 前綴（舊賽分頁 G，優先／其他分頁 N）。"""
    return "G" if sheet_name.strip() == legacy_sheet.strip() else "N"


def parse_max_job_number(rows: list[dict[str, Any]], prefix: str) -> int:
    """從既有列清單解析指定前綴之最大流水號（例如 N003 -> 3），無則回傳 0。"""
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$", re.IGNORECASE)
    max_num = 0
    for row in rows:
        job_id = str(row.get("job_id") or "").strip()
        m = pattern.match(job_id)
        if m:
            num = int(m.group(1))
            if num > max_num:
                max_num = num
    return max_num


def format_job_id(prefix: str, number: int) -> str:
    """格式化 job_id（至少 3 碼補零，如 N001、G171）。"""
    return f"{prefix}{number:03d}"


def _extract_job_number_with_prefix(job_id: str, prefix: str) -> Optional[int]:
    m = re.match(rf"^{re.escape(prefix)}(\d+)$", (job_id or "").strip(), re.IGNORECASE)
    return int(m.group(1)) if m else None


def _is_permission_or_api_error(err: Exception) -> bool:
    """判定例外是否屬於權限不足、Scope 缺失或 Google Sheets API 未啟用。"""
    text = str(err)
    lower = text.lower()
    keywords = (
        "access_token_scope_insufficient",
        "insufficientpermissions",
        "insufficient authentication scopes",
        "service_disabled",
        "permission_denied",
        "sheets api has not been used",
        "has not been enabled",
        "invalid_scope",
    )
    if any(kw in lower for kw in keywords):
        return True
    resp = getattr(err, "resp", None)
    status = getattr(resp, "status", None)
    if status == 403:
        return True
    return False


def _is_missing_sheet_error(err: Exception) -> bool:
    """判定例外是否為工作表分頁不存在（HTTP 400 Unable to parse range）。"""
    lower = str(err).lower()
    return (
        "unable to parse range" in lower
        or "sheet not found" in lower
        or "could not find" in lower
    )


def build_sheets_service(creds: Any = None) -> Any:
    """建置 Google Sheets API v4 服務客戶端（需具備 spreadsheets scope）。"""
    if build is None:
        raise RuntimeError(
            "尚未安裝 google-api-python-client，請執行: pip install -r requirements-highlights.txt"
        )
    try:
        resolved_creds = creds or build_google_credentials(
            scopes=SHEETS_SCOPES,
            token_env_name="GOOGLE_REFRESH_TOKEN",
        )
    except Exception as err:
        if _is_permission_or_api_error(err) or "scope" in str(err).lower():
            raise RuntimeError(
                "Google OAuth Refresh Token 缺少 spreadsheets 權限（invalid_scope）。"
                "請先於 Google Cloud Console 啟用 Google Sheets API，再執行："
                " `.venv\\Scripts\\python.exe scripts/setup_google_oauth.py --mode drive --write-env`"
                " 更新 .env 與 GitHub Secret GOOGLE_REFRESH_TOKEN。"
            ) from err
        raise
    return build("sheets", "v4", credentials=resolved_creds, cache_discovery=False)


def _rows_from_sheet_values(
    values: list[list[Any]], sheet_name: str
) -> list[dict[str, Any]]:
    """將 Sheets values.get 回傳的二維陣列轉為帶欄位名稱之 dict 清單。"""
    if not values:
        return []
    headers = [str(h or "").strip() for h in values[0]]
    rows: list[dict[str, Any]] = []
    for raw_row in values[1:]:
        if not any(str(cell or "").strip() for cell in raw_row):
            continue
        item: dict[str, Any] = {"_sheet_name": sheet_name}
        for idx, col_name in enumerate(headers):
            if not col_name:
                continue
            item[col_name] = str(raw_row[idx]).strip() if idx < len(raw_row) else ""
        rows.append(item)
    return rows


def read_sheet_queues_and_config(
    sheets_service: Any,
    spreadsheet_id: str,
    target_sheet: Optional[str] = None,
    *,
    legacy_sheet: str = DEFAULT_LEGACY_QUEUE_SHEET,
    config_sheet: str = DEFAULT_CONFIG_SHEET,
) -> tuple[dict[str, str], str, list[dict[str, Any]], list[dict[str, Any]], int]:
    """讀取 CONFIG 與雙佇列分頁，回傳 (config, 目標分頁, 目標分頁列, 跨分頁聯集列, 下一編號)。"""
    # 1. 讀取 CONFIG
    try:
        cfg_resp = (
            sheets_service.spreadsheets()
            .values()
            .get(spreadsheetId=spreadsheet_id, range=f"{config_sheet}!A1:C")
            .execute()
        )
    except Exception as err:
        if _is_permission_or_api_error(err):
            raise RuntimeError(
                "無法存取 Google Sheets API（權限不足或 API 未啟用）。"
                "請確認已於 GCP 啟用 Google Sheets API，並重跑 "
                "`scripts/setup_google_oauth.py --mode drive --write-env` 更新 Token。"
                f" 原始錯誤：{err}"
            ) from err
        raise RuntimeError(f"讀取 {config_sheet} 分頁失敗：{err}") from err

    config: dict[str, str] = {}
    for row in cfg_resp.get("values") or []:
        if not row:
            continue
        key = str(row[0] or "").strip()
        if not key or key.lower() in _CONFIG_HEADER_KEYS:
            continue
        val = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
        config[key] = val

    # 2. 解析目標寫入分頁
    resolved_target = (
        (target_sheet or "").strip()
        or (config.get("PRIORITY_QUEUE_SHEET") or "").strip()
        or DEFAULT_PRIORITY_QUEUE_SHEET
    )

    # 3. 建構保序去重的讀取分頁列表（確保聯集涵蓋雙佇列）
    sheets_to_read: list[str] = []
    for name in (resolved_target, DEFAULT_PRIORITY_QUEUE_SHEET, legacy_sheet):
        clean = (name or "").strip()
        if clean and clean not in sheets_to_read:
            sheets_to_read.append(clean)

    # 4. 逐一讀取分頁
    rows_by_sheet: dict[str, list[dict[str, Any]]] = {}
    for sheet_name in sheets_to_read:
        try:
            resp = (
                sheets_service.spreadsheets()
                .values()
                .get(spreadsheetId=spreadsheet_id, range=f"{sheet_name}!A1:R")
                .execute()
            )
        except Exception as err:
            if _is_permission_or_api_error(err):
                raise RuntimeError(
                    "無法讀取 Google Sheets 分頁（權限不足或 API 未啟用）。"
                    "請確認已於 GCP 啟用 Google Sheets API，並重跑 "
                    "`scripts/setup_google_oauth.py --mode drive --write-env` 更新 Token。"
                    f" 原始錯誤：{err}"
                ) from err
            if sheet_name == resolved_target:
                raise RuntimeError(
                    f"讀取目標佇列分頁 `{sheet_name}` 失敗：{err}"
                ) from err
            if _is_missing_sheet_error(err):
                print(
                    f"  [WARN] 輔助去重分頁 `{sheet_name}` 尚未建立，暫視為空清單。",
                    flush=True,
                )
            else:
                print(
                    f"  [WARN] 讀取輔助去重分頁 `{sheet_name}` 失敗，暫視為空清單：{err}",
                    flush=True,
                )
            rows_by_sheet[sheet_name] = []
            continue

        values = resp.get("values") or []
        rows_by_sheet[sheet_name] = _rows_from_sheet_values(values, sheet_name)

    target_rows = rows_by_sheet.get(resolved_target, [])
    union_rows: list[dict[str, Any]] = []
    for sheet_name in sheets_to_read:
        union_rows.extend(rows_by_sheet.get(sheet_name, []))

    prefix = resolve_job_id_prefix(resolved_target, legacy_sheet=legacy_sheet)
    next_job_num = parse_max_job_number(target_rows, prefix) + 1
    return config, resolved_target, target_rows, union_rows, next_job_num


def _collect_existing_dedup_sets(
    existing_rows: Optional[list[dict[str, Any]]],
    manifest_dir: Path | str,
) -> tuple[set[str], set[str], set[str]]:
    """彙整跨雙分頁之 yt_video_id、official_game_id 與本地 Manifest 快取 ID。"""
    existing_yt_ids: set[str] = set()
    existing_official_game_ids: set[str] = set()

    for row in existing_rows or []:
        for col in ("yt_video_id", "youtube_url", "youtube_url_2"):
            existing_yt_ids.update(extract_all_youtube_ids(row.get(col)))
        gid = str(row.get("official_game_id") or "").strip()
        if gid:
            existing_official_game_ids.add(gid)
        pbp_gid = extract_official_game_id(row.get("official_pbp_url"))
        if pbp_gid:
            existing_official_game_ids.add(pbp_gid)

    manifest_yt_ids: set[str] = set()
    manifest_path = Path(manifest_dir)
    if manifest_path.is_dir():
        for fp in manifest_path.glob("*.json"):
            if fp.name == "manifest_index.json":
                continue
            stem_id = extract_youtube_video_id(fp.stem)
            if stem_id:
                manifest_yt_ids.add(stem_id)

    return existing_yt_ids, existing_official_game_ids, manifest_yt_ids


def _build_game_name(entry: dict[str, Any]) -> str:
    """優先取第 1 段原片標題並清理；若無標題則組裝 {age_group}_{away}_vs_{home}。"""
    videos = entry.get("videos") or []
    first_title = str(videos[0].get("title") or "").strip() if videos else ""
    if first_title:
        try:
            return sanitize_game_name(first_title)
        except ValueError:
            pass
    age_group = str(entry.get("age_group") or "").strip()
    away_team = str(entry.get("away_team") or "").strip()
    home_team = str(entry.get("home_team") or "").strip()
    fallback = "_".join(part for part in (age_group, f"{away_team}_vs_{home_team}") if part)
    return sanitize_game_name(fallback)


def detect_enqueue_candidates(
    db_path: Path | str = DEFAULT_DB_PATH,
    existing_rows: Optional[list[dict[str, Any]]] = None,
    *,
    manifest_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
    since_date: Optional[str] = DEFAULT_SINCE_DATE,
    backfill_match_ids: Optional[Iterable[int]] = None,
    parse_only: bool = False,
    cache_dir: Optional[Path] = None,
    raw_team_html_dir: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """執行 6 項入列條件篩選與 match_events 禮貌驗證，回傳待入列候選場次清單。"""
    existing_yt_ids, existing_official_game_ids, manifest_yt_ids = (
        _collect_existing_dedup_sets(existing_rows, manifest_dir)
    )

    backfill_ids = sorted({int(mid) for mid in (backfill_match_ids or ())})
    conn = get_db_connection(db_path)
    try:
        where_clauses = [
            "m.away_score IS NOT NULL",
            "m.home_score IS NOT NULL",
            "m.pbp_url IS NOT NULL",
            "TRIM(m.pbp_url) != ''",
        ]
        params: list[Any] = []
        if backfill_ids:
            ph = ",".join("?" for _ in backfill_ids)
            where_clauses.append(f"m.id IN ({ph})")
            params.extend(backfill_ids)
        elif since_date:
            where_clauses.append("m.match_date_iso >= ?")
            params.append(since_date.strip())

        sql = f"""
            SELECT m.id AS match_id,
                   m.match_date_iso,
                   m.match_time,
                   m.away_team,
                   m.home_team,
                   m.away_score,
                   m.home_score,
                   m.boxscore_url,
                   m.pbp_url,
                   l.age_group,
                   l.division,
                   l.league_title,
                   (SELECT COUNT(*) FROM match_events me WHERE me.match_id = m.id) AS event_count,
                   (SELECT COUNT(*) FROM match_highlights mh WHERE mh.match_id = m.id) AS highlight_count,
                   mv.video_id,
                   mv.sort_order,
                   yv.url AS yt_url,
                   yv.title AS yt_title
            FROM matches m
            JOIN leagues l ON m.league_id = l.league_id
            LEFT JOIN match_videos mv ON mv.match_id = m.id
            LEFT JOIN youtube_videos yv ON yv.video_id = mv.video_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY m.match_date_iso ASC, m.match_time ASC, m.id ASC, mv.sort_order ASC
        """
        raw_rows = conn.execute(sql, params).fetchall()

        # 條件 4：海盜內戰雙視角歸併（以 event_key = pbp_url or boxscore_url 歸併）
        grouped: dict[str, dict[str, Any]] = {}
        seen_match_counts: dict[str, set[int]] = {}
        for row in raw_rows:
            pbp_url = str(row["pbp_url"] or "").strip()
            boxscore_url = str(row["boxscore_url"] or "").strip()
            match_id = int(row["match_id"])
            event_key = pbp_url or boxscore_url or f"match:{match_id}"

            entry = grouped.get(event_key)
            if entry is None:
                entry = {
                    "event_key": event_key,
                    "match_ids": set(),
                    "match_date_iso": str(row["match_date_iso"] or "").strip(),
                    "match_time": str(row["match_time"] or "").strip(),
                    "away_team": str(row["away_team"] or "").strip(),
                    "home_team": str(row["home_team"] or "").strip(),
                    "away_score": row["away_score"],
                    "home_score": row["home_score"],
                    "boxscore_url": boxscore_url,
                    "pbp_url": pbp_url,
                    "official_game_id": extract_official_game_id(pbp_url),
                    "age_group": str(row["age_group"] or "").strip(),
                    "division": str(row["division"] or "").strip(),
                    "league_title": str(row["league_title"] or "").strip(),
                    "event_count": 0,
                    "highlight_count": 0,
                    "_videos_by_id": {},
                }
                grouped[event_key] = entry
                seen_match_counts[event_key] = set()
            elif not entry["boxscore_url"] and boxscore_url:
                entry["boxscore_url"] = boxscore_url

            entry["match_ids"].add(match_id)
            if match_id not in seen_match_counts[event_key]:
                seen_match_counts[event_key].add(match_id)
                entry["event_count"] += int(row["event_count"] or 0)
                entry["highlight_count"] += int(row["highlight_count"] or 0)

            video_id = str(row["video_id"] or "").strip()
            yt_url = str(row["yt_url"] or "").strip()
            if video_id and yt_url and video_id not in entry["_videos_by_id"]:
                sort_order = (
                    int(row["sort_order"]) if row["sort_order"] is not None else 0
                )
                entry["_videos_by_id"][video_id] = {
                    "video_id": video_id,
                    "url": yt_url,
                    "title": str(row["yt_title"] or "").strip(),
                    "sort_order": sort_order,
                }

        # 條件 2 + 條件 5 前置過濾
        prefiltered: list[dict[str, Any]] = []
        for entry in grouped.values():
            videos = sorted(
                entry.pop("_videos_by_id").values(),
                key=lambda v: (v["sort_order"], v["video_id"]),
            )
            entry["videos"] = videos
            entry["match_ids"] = sorted(entry["match_ids"])

            if not videos:
                continue
            if entry["highlight_count"] > 0:
                continue

            video_ids = {v["video_id"] for v in videos}
            if video_ids & existing_yt_ids:
                continue
            if video_ids & manifest_yt_ids:
                continue
            if (
                entry["official_game_id"]
                and entry["official_game_id"] in existing_official_game_ids
            ):
                continue

            prefiltered.append(entry)

        # 條件 3：針對 match_events == 0 且具 boxscore_url 之候選新場次禮貌驗證
        need_verify_ids = sorted(
            {
                mid
                for entry in prefiltered
                if entry["event_count"] == 0 and entry["boxscore_url"]
                for mid in entry["match_ids"]
            }
        )
    finally:
        conn.close()

    if need_verify_ids:
        print(
            f"[*] 對 {len(need_verify_ids)} 筆新完賽候選 match_id 驗證官方逐打席文字紀錄...",
            flush=True,
        )
        fetch_kwargs: dict[str, Any] = {
            "db_path": db_path,
            "since_date": None,  # 必須明確傳 None，避免預設 2026-10-01 過濾回補舊場次
            "match_ids": need_verify_ids,
            "parse_only": parse_only,
        }
        if cache_dir is not None:
            fetch_kwargs["cache_dir"] = cache_dir
        if raw_team_html_dir is not None:
            fetch_kwargs["raw_team_html_dir"] = raw_team_html_dir
        fetch_and_parse_matches(**fetch_kwargs)

        # 重新查詢這批 match_id 的實質 match_events 筆數
        conn = get_db_connection(db_path)
        try:
            ph = ",".join("?" for _ in need_verify_ids)
            refreshed = {
                int(r["match_id"]): int(r["cnt"])
                for r in conn.execute(
                    f"""
                    SELECT match_id, COUNT(*) AS cnt
                    FROM match_events
                    WHERE match_id IN ({ph})
                    GROUP BY match_id
                    """,
                    need_verify_ids,
                ).fetchall()
            }
        finally:
            conn.close()

        for entry in prefiltered:
            if entry["event_count"] == 0:
                entry["event_count"] = sum(
                    refreshed.get(mid, 0) for mid in entry["match_ids"]
                )

    candidates: list[dict[str, Any]] = []
    for entry in prefiltered:
        if entry["event_count"] <= 0:
            continue
        entry["game_date"] = normalize_game_date(entry["match_date_iso"])
        entry["game_name"] = _build_game_name(entry)
        candidates.append(entry)

    candidates.sort(
        key=lambda c: (
            c["match_date_iso"],
            c["match_time"],
            c["official_game_id"],
            c["event_key"],
        )
    )
    return candidates


def format_queue_row(
    candidate: dict[str, Any], next_job_id: str, delimiter: str = ","
) -> list[str]:
    """組裝對齊 A–P 共 16 欄之 Google Sheet 佇列寫入列。"""
    videos = candidate.get("videos") or []
    urls = [str(v.get("url") or "").strip() for v in videos if str(v.get("url") or "").strip()]
    primary_yt_id = str(videos[0].get("video_id") or "").strip() if videos else ""
    if not primary_yt_id and urls:
        primary_yt_id = extract_youtube_video_id(urls[0]) or ""

    if len(urls) == 1:
        youtube_url = urls[0]
        youtube_url_2 = ""
    elif len(urls) == 2:
        youtube_url = urls[0]
        youtube_url_2 = urls[1]
    elif len(urls) >= 3:
        youtube_url = delimiter.join(urls)
        youtube_url_2 = ""
    else:
        raise ValueError(f"場次 {candidate.get('event_key')} 缺少有效 YouTube 影片網址")

    game_date = candidate.get("game_date") or normalize_game_date(
        str(candidate.get("match_date_iso") or "")
    )
    game_name = candidate.get("game_name") or _build_game_name(candidate)
    pbp_url = str(candidate.get("pbp_url") or "").strip()
    official_game_id = (
        str(candidate.get("official_game_id") or "").strip()
        or extract_official_game_id(pbp_url)
    )

    return [
        next_job_id,
        game_date,
        game_name,
        youtube_url,
        primary_yt_id,
        pbp_url,
        official_game_id,
        "FALSE",
        "PENDING",
        "0",
        "",
        "",
        "",
        "",
        "",
        youtube_url_2,
    ]


def append_queue_rows(
    sheets_service: Any,
    spreadsheet_id: str,
    sheet_name: str,
    rows: list[list[str]],
) -> int:
    """僅於目標分頁尾端安全追加新列（絕不覆寫進行中列）。"""
    if not rows:
        return 0
    sheets_service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"{sheet_name}!A:P",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ).execute()
    return len(rows)


def _reactivate_completed_status(
    sheets_service: Any,
    spreadsheet_id: str,
    config_sheet: str = DEFAULT_CONFIG_SHEET,
) -> bool:
    """將 CONFIG!STATUS 由 COMPLETED 安全喚醒回 ACTIVE（其他狀態絕不異動）。"""
    resp = (
        sheets_service.spreadsheets()
        .values()
        .get(spreadsheetId=spreadsheet_id, range=f"{config_sheet}!A1:B")
        .execute()
    )
    values = resp.get("values") or []
    for row_idx, row in enumerate(values, start=1):
        if not row:
            continue
        key = str(row[0] or "").strip()
        val = str(row[1]).strip() if len(row) > 1 and row[1] is not None else ""
        if key == "STATUS":
            if val != "COMPLETED":
                return False
            sheets_service.spreadsheets().values().update(
                spreadsheetId=spreadsheet_id,
                range=f"{config_sheet}!B{row_idx}",
                valueInputOption="USER_ENTERED",
                body={"values": [["ACTIVE"]]},
            ).execute()
            return True
    return False


def _parse_int_config(raw: str, default: int = 0) -> int:
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _write_github_step_summary(summary: dict[str, Any]) -> None:
    """若處於 GitHub Actions 環境且有 GITHUB_STEP_SUMMARY，附加繁體中文 Markdown 摘要。"""
    summary_path = (os.environ.get("GITHUB_STEP_SUMMARY") or "").strip()
    if not summary_path:
        return
    mode_label = "預覽模式 (`--dry-run`)" if summary["dry_run"] else "正式追加"
    lines = [
        "### 新場次自動入列 Google Sheet 摘要",
        f"- **執行模式**：{mode_label}",
        f"- **目標分頁**：`{summary['target_sheet']}`",
        f"- **目前 `CONFIG!STATUS`**：`{summary['config_status'] or '(未設定)'}`",
        f"- **偵測候選場次**：`{summary['candidates_count']}`",
        f"- **實際追加列數**：`{summary['appended_count']}`",
    ]
    if summary.get("reactivated"):
        lines.append("- **狀態喚醒**：已將 `CONFIG!STATUS` 由 `COMPLETED` 喚醒為 `ACTIVE`")
    for w in summary.get("warnings") or []:
        lines.append(f"- ⚠️ {w}")
    for info in summary.get("infos") or []:
        lines.append(f"- ℹ️ {info}")
    if summary.get("rows"):
        lines.extend(
            [
                "",
                "| job_id | game_date | game_name | yt_video_id | official_game_id | youtube_url_2 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for r in summary["rows"]:
            lines.append(
                f"| `{r[0]}` | `{r[1]}` | {r[2]} | `{r[4]}` | `{r[6]}` | {r[15] or '-'} |"
            )
    with Path(summary_path).open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n\n")


def sync_new_matches_to_sheet(
    spreadsheet_id: str,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    manifest_dir: Path | str = DEFAULT_MANIFEST_CACHE_DIR,
    target_sheet: Optional[str] = None,
    legacy_sheet: str = DEFAULT_LEGACY_QUEUE_SHEET,
    config_sheet: str = DEFAULT_CONFIG_SHEET,
    since_date: Optional[str] = DEFAULT_SINCE_DATE,
    backfill_match_ids: Optional[Iterable[int]] = None,
    dry_run: bool = False,
    parse_only: bool = False,
    reactivate_completed: bool = False,
    write_step_summary: bool = False,
    sheets_service: Any = None,
    cache_dir: Optional[Path] = None,
    raw_team_html_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """偵測新完賽文字紀錄場次並安全追加至 Google Sheet 佇列分頁。"""
    resolved_sheet_id = (spreadsheet_id or "").strip()
    if not resolved_sheet_id:
        raise RuntimeError(
            "未指定 Google Sheet ID（請設定環境變數 GDRIVE_BATCH_QUEUE_SHEET_ID 或傳入 --sheet-id）。"
        )

    service = sheets_service or build_sheets_service()
    config, resolved_target, _target_rows, union_rows, next_job_num = (
        read_sheet_queues_and_config(
            service,
            resolved_sheet_id,
            target_sheet=target_sheet,
            legacy_sheet=legacy_sheet,
            config_sheet=config_sheet,
        )
    )

    delimiter = config.get("MULTI_URL_DELIMITER") or ","
    config_status = (config.get("STATUS") or "").strip().upper()
    is_priority_sheet = resolved_target.strip() != legacy_sheet.strip()
    prefix = resolve_job_id_prefix(resolved_target, legacy_sheet=legacy_sheet)

    candidates = detect_enqueue_candidates(
        db_path=db_path,
        existing_rows=union_rows,
        manifest_dir=manifest_dir,
        since_date=since_date,
        backfill_match_ids=backfill_match_ids,
        parse_only=parse_only,
        cache_dir=cache_dir,
        raw_team_html_dir=raw_team_html_dir,
    )

    rows: list[list[str]] = []
    for offset, cand in enumerate(candidates):
        job_id = format_job_id(prefix, next_job_num + offset)
        rows.append(format_queue_row(cand, job_id, delimiter=delimiter))

    warnings: list[str] = []
    infos: list[str] = []

    if rows and config_status in ("PAUSED", "AUTO_PAUSED"):
        msg = (
            f"CONFIG!STATUS 目前為 {config_status}，僅追加 {len(rows)} 筆 PENDING 新列至 "
            f"`{resolved_target}`，絕不自動恢復 ACTIVE，請確認原因後再手動切換。"
        )
        warnings.append(msg)
        print(f"[WARN] {msg}", flush=True)

    # 波次上限提示（僅通知，不寫入 CONFIG）
    if rows:
        last_num = next_job_num + len(rows) - 1
        if not is_priority_sheet:
            wave_limit = _extract_job_number_with_prefix(
                config.get("WAVE_END_JOB_ID", ""), "G"
            )
            if wave_limit is not None and last_num > wave_limit:
                msg = (
                    f"新追加舊分頁編號 {format_job_id('G', last_num)} 超過 "
                    f"CONFIG!WAVE_END_JOB_ID ({config.get('WAVE_END_JOB_ID')})，請待建完監控後更新上限。"
                )
                infos.append(msg)
                print(f"[INFO] {msg}", flush=True)
        else:
            prio_bucket = _parse_int_config(config.get("PRIORITY_BUCKET_SIZE", "0"), 0)
            if prio_bucket > 0:
                prio_limit = _extract_job_number_with_prefix(
                    config.get("PRIORITY_WAVE_END_JOB_ID", ""), "N"
                )
                if prio_limit is not None and last_num > prio_limit:
                    msg = (
                        f"優先分頁目前為獨立監控模式（PRIORITY_BUCKET_SIZE={prio_bucket}），"
                        f"新編號 {format_job_id('N', last_num)} 超過 PRIORITY_WAVE_END_JOB_ID "
                        f"({config.get('PRIORITY_WAVE_END_JOB_ID')})，請確認監控配額並更新上限。"
                    )
                    infos.append(msg)
                    print(f"[INFO] {msg}", flush=True)

    appended_count = 0
    reactivated = False
    if dry_run:
        print(
            f"[DRY-RUN] 目標分頁 `{resolved_target}`：偵測到 {len(rows)} 筆待入列場次（零寫入）。",
            flush=True,
        )
        for r in rows:
            print(
                f"  - {r[0]} | {r[1]} | {r[2]} | yt={r[4]} | pbp_id={r[6]} | url2={r[15] or '-'}",
                flush=True,
            )
    elif rows:
        appended_count = append_queue_rows(
            service, resolved_sheet_id, resolved_target, rows
        )
        print(
            f"[OK] 已追加 {appended_count} 筆 PENDING 至 `{resolved_target}` "
            f"({rows[0][0]} ~ {rows[-1][0]})。",
            flush=True,
        )
        prio_bucket = _parse_int_config(config.get("PRIORITY_BUCKET_SIZE", "0"), 0)
        if (
            reactivate_completed
            and is_priority_sheet
            and config_status == "COMPLETED"
            and prio_bucket == 0
        ):
            reactivated = _reactivate_completed_status(
                service, resolved_sheet_id, config_sheet=config_sheet
            )
            if reactivated:
                msg = "已偵測到常駐單一監控模式（PRIORITY_BUCKET_SIZE=0），自動將 CONFIG!STATUS 由 COMPLETED 喚醒為 ACTIVE。"
                infos.append(msg)
                print(f"[INFO] {msg}", flush=True)
    else:
        print(
            f"[INFO] 目標分頁 `{resolved_target}`：無符合條件之新完賽場次需入列。",
            flush=True,
        )

    summary = {
        "target_sheet": resolved_target,
        "config_status": config_status,
        "candidates_count": len(candidates),
        "appended_count": appended_count,
        "dry_run": dry_run,
        "reactivated": reactivated,
        "warnings": warnings,
        "infos": infos,
        "rows": rows,
    }
    if write_step_summary:
        _write_github_step_summary(summary)
    return summary


def _parse_backfill_ids(raw: Optional[str]) -> Optional[list[int]]:
    if not raw:
        return None
    ids: list[int] = []
    for token in re.split(r"[\s,]+", raw.strip()):
        if not token:
            continue
        ids.append(int(token))
    return ids or None


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="偵測新完賽且具官方逐打席文字紀錄之比賽，跨雙分頁去重後自動入列 Google Sheet。"
    )
    parser.add_argument(
        "--sheet-id",
        type=str,
        default=None,
        help="批次佇列 Google Sheet ID（預設讀取環境變數 GDRIVE_BATCH_QUEUE_SHEET_ID）",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=DEFAULT_DB_PATH,
        help="SQLite 資料庫路徑（預設：data/pirates.db）",
    )
    parser.add_argument(
        "--manifest-dir",
        type=Path,
        default=DEFAULT_MANIFEST_CACHE_DIR,
        help="本地去敏 Manifest 快取目錄（預設：data/gemini_manifests）",
    )
    parser.add_argument(
        "--target-sheet",
        type=str,
        default=None,
        help="覆寫寫入分頁名稱（預設讀取 CONFIG!PRIORITY_QUEUE_SHEET 或 new_games_queue）",
    )
    parser.add_argument(
        "--since",
        type=str,
        default=DEFAULT_SINCE_DATE,
        help="歷史切齊起始日期 YYYY-MM-DD（預設：2026-12-01）",
    )
    parser.add_argument(
        "--backfill-match-ids",
        type=str,
        default=None,
        help="選填：指定補派之 match_id（逗號分隔），啟用時忽略 --since 限制",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="僅預覽偵測與格式化結果，不寫入 Google Sheet",
    )
    parser.add_argument(
        "--parse-only",
        action="store_true",
        help="驗證 match_events 時僅讀取本地 HTML 快取，不連線 myscore.games",
    )
    parser.add_argument(
        "--reactivate-completed",
        action="store_true",
        help="僅當目標為優先分頁、CONFIG!STATUS==COMPLETED 且 PRIORITY_BUCKET_SIZE==0 時自動喚醒為 ACTIVE",
    )
    parser.add_argument(
        "--write-step-summary",
        action="store_true",
        help="若於 GitHub Actions 執行，將繁體中文摘要寫入 GITHUB_STEP_SUMMARY",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    _load_env_if_available()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = _build_arg_parser().parse_args(argv)
    sheet_id = (
        args.sheet_id or os.environ.get("GDRIVE_BATCH_QUEUE_SHEET_ID") or ""
    ).strip()

    try:
        sync_new_matches_to_sheet(
            spreadsheet_id=sheet_id,
            db_path=args.db,
            manifest_dir=args.manifest_dir,
            target_sheet=args.target_sheet,
            since_date=args.since,
            backfill_match_ids=_parse_backfill_ids(args.backfill_match_ids),
            dry_run=args.dry_run,
            parse_only=args.parse_only,
            reactivate_completed=args.reactivate_completed,
            write_step_summary=args.write_step_summary,
        )
    except Exception as exc:
        print(f"[ERROR] {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
